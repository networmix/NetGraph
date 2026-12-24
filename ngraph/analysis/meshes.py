"""Install mesh LSP sets and carry separate demand claims on them."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from fractions import Fraction
from heapq import heapify, heappop, heappush
from re import fullmatch

import netgraph_core as ngc
import numpy as np

from ngraph._errors import InputError, InputPath, UnitRangeError
from ngraph.analysis.demands import materialize_config, mesh_pairs, named_routes
from ngraph.analysis.flow_results import Program, Tunnel
from ngraph.analysis.last_resort import te_config
from ngraph.analysis.placement_values import _Draw, _plan, _program
from ngraph.analysis.states import native_forwarding
from ngraph.analysis.units import LIMIT, split_units
from ngraph.model._typed_network import DirectedLink, SyntheticIngress
from ngraph.model.demand import DistributedTE, Mesh
from ngraph.results import Termination

_SETUP = ngc.OutputOptions(program=True)


@dataclass(frozen=True)
class _Set:
    head: int
    tail: int
    config: ngc.FlowPolicyConfig
    rows: tuple[int, ...]

    @property
    def reserving(self):
        return isinstance(self.config.routing, ngc.DistributedTE)

    def policy(self, ledger, mask):
        return ngc.FlowPolicy(ledger, (self.head,), (self.tail,), self.config, mask)


@dataclass(frozen=True)
class _Entry:
    tunnel: Tunnel
    head: int
    source: int
    path: ngc.Path | None
    edges: tuple[int, ...]
    assigned: int


@dataclass(frozen=True)
class MeshInstall:
    """One leaf's attribution on its shared, graph-bound LSP sets.

    Without a mesh name, the entries are the LSPs of an ordinary program.
    """

    mesh: str | None
    destination_path: InputPath
    program: Program
    heads: tuple[int, ...]
    physical_sources: tuple[int, ...]
    entries: tuple[tuple[_Entry, ...], ...]
    pending: tuple[tuple[int, int], ...]
    injected: int
    weighted: bool = False
    """Heads split by the LSPs' own weights and not equally."""

    @property
    def where(self):
        return "" if self.mesh is None else f"mesh {self.mesh}: "

    def render(self, graph, allowed, capacities, redirected, withdrawn):
        active, states = [], []
        source_up = allowed.node_allowed()
        edge_up = allowed.edge_allowed()
        for group in self.entries:
            for entry in group:
                state = entry.tunnel.status
                units = redirected.get(entry.tunnel.entry_id, entry.assigned)
                if entry.path is not None:
                    if entry.tunnel.entry_id in withdrawn:
                        state = "failed"
                    elif not all(edge_up[edge] for edge in entry.edges):
                        state = "blackholed"
                    elif any(not capacities[edge] for edge in entry.edges):
                        state = "blackholed"
                states.append(state)
                if entry.path is not None and units and source_up[entry.source]:
                    active.append((entry, units))

        def replay(paths):
            injections: dict[int, int] = defaultdict(int)
            routes = []
            for entry, units in paths:
                injections[entry.head] += units
                routes.append(ngc.RouteDefinition(entry.head, entry.path, weight=units))
            entries = tuple(entry for entry, _ in paths)
            native = ngc.ForwardingProgram.from_routes(
                graph,
                tuple(injections),
                tuple(
                    sorted(
                        {
                            entry.path.destination()
                            for entry in entries
                            if entry.path is not None
                        }
                    )
                ),
                routes,
            )
            return ngc.ForwardingReplay(native, tuple(injections.items())), entries

        targets = {
            entry.path.destination() for entry, _ in active if entry.path is not None
        }
        groups = [active] if active else []
        crossing = None
        if len(targets) > 1:
            ends = graph.edge_destinations()
            for entry, _ in active:
                through = next(
                    (
                        int(ends[edge])
                        for edge in entry.edges[:-1]
                        if ends[edge] in targets
                    ),
                    None,
                )
                if through is not None:
                    assert entry.path is not None
                    crossing = (entry.path.destination(), through)
                    break
            if crossing is not None:
                # The native constructor treats all of a program's destinations
                # as terminal. Keep paths that cross another tail in separate
                # pieces of the row while preserving their reported entry IDs.
                groups = [
                    [
                        item
                        for item in active
                        if item[0].path is not None
                        and item[0].path.destination() == tail
                    ]
                    for tail in sorted(targets)
                ]
        return _Rendered(
            tuple(replay(paths) for paths in groups), tuple(states), crossing
        )


@dataclass(frozen=True)
class _Source:
    source: int
    offered: int | None
    admitted: int
    delivered: int
    source_drops: int
    total_edge_drops: int


@dataclass(frozen=True)
class _Reading:
    entry_id: int
    head: int
    status: str
    assigned: int
    delivered: int
    total_edge_drops: int


@dataclass(frozen=True)
class MeshDelivery:
    delivered: int
    source_drops: int
    edge_drops: tuple[tuple[int, int], ...]
    edge_flows: tuple[tuple[int, int], ...]
    by_source: tuple[_Source, ...]
    by_tunnel: tuple[_Reading, ...]


@dataclass(frozen=True)
class _Rendered:
    pieces: tuple[tuple[ngc.ForwardingReplay, tuple[_Entry, ...]], ...]
    states: tuple[str, ...]
    crossing: tuple[int, int] | None

    def read(self, results, installed, lossy, replaying, topology, carried_edges):
        carried: dict[int, int] = defaultdict(int)
        drops: dict[int, int] = defaultdict(int)
        readings = {}
        edge_flows: dict[int, int] = defaultdict(int)
        edge_drops: dict[int, int] = defaultdict(int)
        used, shared = set(), set()
        offered = dict.fromkeys(
            installed.physical_sources if replaying else installed.heads, 0
        )
        for source, units in installed.pending:
            if source in offered:
                offered[source] += units
        for _, entries in self.pieces:
            row = next(results)
            if len(self.pieces) > 1:
                # Count arrivals, including those lost here, but not a path
                # whose traffic was already lost upstream.
                edges = {
                    edge
                    for amounts in (row.edge_flows, row.edge_drops)
                    for edge, units in amounts
                    if units
                }
                shared.update(used & edges)
                used.update(edges)
            for edge, units in row.edge_flows:
                edge_flows[edge] += units
            for edge, units in row.edge_drops:
                edge_drops[edge] += units
            for entry, delivery in zip(entries, row.by_tunnel, strict=True):
                source = entry.source if replaying else entry.head
                carried[source] += delivery.delivered
                drops[source] += delivery.total_edge_drops
                readings[entry.tunnel.entry_id] = delivery
        if shared.intersection(edge_drops, carried_edges):
            assert self.crossing is not None
            tail, through = (topology.node_names[node] for node in self.crossing)
            raise InputError(
                installed.destination_path,
                f"{installed.where}an LSP to tail {tail} passes tail {through} "
                "of the same combined destination. Core cannot replay it as one claim "
                "on a congested direction. Ask for the tails as separate demands or "
                "exclude the crossing",
                tuple(
                    topology._public_names[node]
                    for node in installed.program.destinations
                ),
            )
        all_entries = tuple(entry for group in installed.entries for entry in group)
        for entry in all_entries:
            offered[entry.source if replaying else entry.head] += entry.assigned
        sources = tuple(
            _Source(
                source,
                units if lossy else None,
                units,
                carried[source],
                units - carried[source] - drops[source],
                drops[source],
            )
            for source, units in sorted(offered.items())
        )
        tunnels = []
        for entry, state in zip(all_entries, self.states, strict=True):
            delivery = readings.get(entry.tunnel.entry_id)
            tunnels.append(
                _Reading(
                    entry.tunnel.entry_id,
                    entry.head,
                    state,
                    0 if delivery is None else delivery.assigned,
                    0 if delivery is None else delivery.delivered,
                    0 if delivery is None else delivery.total_edge_drops,
                )
            )
        return MeshDelivery(
            sum(carried.values()),
            installed.injected - sum(carried.values()) - sum(edge_drops.values()),
            tuple(sorted(edge_drops.items())),
            tuple(sorted(edge_flows.items())),
            sources,
            tuple(tunnels),
        )


def deliver(
    topology,
    replays,
    mask,
    available,
    repair,
    switch,
    *,
    lossy=True,
    capacities=None,
    replaying=False,
):
    """Use one native loss-sharing batch while retaining each leaf's attribution."""
    graph = topology.graph
    replays = tuple(
        _bind(topology, row)
        if HeadGroups(topology, (row,)).switches(mask, repair, switch) != ()
        else row
        for row in replays
    )
    redirected, withdrawn = _redirect(
        replays, graph, mask.edge_allowed(), set(repair), set(switch)
    )
    rendered = [
        row.render(
            graph,
            mask,
            available if capacities is None else capacities,
            redirected[i],
            withdrawn[i],
        )
        if isinstance(row, MeshInstall)
        else None
        for i, row in enumerate(replays)
    ]
    native = tuple(
        piece
        for row, render in zip(replays, rendered, strict=True)
        for piece in (
            tuple(replay for replay, _ in render.pieces)
            if render is not None
            else (row,)
            if isinstance(row, ngc.ForwardingReplay)
            else ()
        )
    )
    deliveries = native_forwarding(
        ngc.replay_forwarding,
        graph,
        native,
        down=mask,
        capacities=available,
        local_repair=repair,
    )
    carried_edges = (
        {edge for row in deliveries for edge, units in row.edge_flows if units}
        if any(render is not None and len(render.pieces) > 1 for render in rendered)
        else ()
    )
    results = iter(deliveries)
    return tuple(
        render.read(results, row, lossy, replaying, topology, carried_edges)
        if render is not None
        else next(results)
        for row, render in zip(replays, rendered, strict=True)
    )


def _withdrawn(graph, allowed, repair, switch, entries):
    """The LSPs one head takes out of its group, and those it leaves broken.

    The head sees its own link go down, and local repair answers for that. An
    LSP that breaks further along is a matter of switchover, which moves traffic
    to live LSPs only. An LSP on a failed own link without repair keeps its share.
    """
    if not repair and not switch:
        return set(), set()
    sources = graph.edge_sources()
    near, far = set(), set()
    for j, entry in enumerate(entries):
        down = [edge for edge in entry.edges if not allowed[edge]]
        if any(int(sources[edge]) == entry.source for edge in down):
            near.add(j)
        elif down:
            far.add(j)
    out = set()
    if repair and len(near) < len(entries):
        out |= near
    if switch:
        out |= far
    return out, near - out


class HeadGroups:
    """The LSP groups of every head, found by the links they use."""

    def __init__(self, topology, rows):
        self._graph = topology.graph
        self._groups = []
        self._by_edge = defaultdict(set)
        for row in rows:
            if not isinstance(row, MeshInstall):
                if row is None or not row.program.tunnels:
                    continue
                row = _bind(topology, row)
            for group in row.entries:
                by_source = defaultdict(list)
                for entry in group:
                    if entry.path is not None:
                        by_source[entry.source].append(entry)
                for head, entries in by_source.items():
                    for entry in entries:
                        for edge in entry.edges:
                            self._by_edge[edge].add(len(self._groups))
                    self._groups.append((head, entries))

    def switches(self, mask, repair, switch):
        """The heads that withdraw every broken LSP they have.

        None if some head withdraws only a part of them, which one flag per head
        does not express.
        """
        allowed = mask.edge_allowed()
        hit = set()
        for edge in np.flatnonzero(~allowed):
            hit |= self._by_edge.get(int(edge), set())
        repairs, switches = set(repair), set(switch)
        answers = {}
        for index in hit:
            head, entries = self._groups[index]
            out, _ = _withdrawn(
                self._graph, allowed, head in repairs, head in switches, entries
            )
            broken = sum(any(not allowed[e] for e in x.edges) for x in entries)
            if out and len(out) < broken:
                return None
            if answers.setdefault(head, bool(out)) != bool(out):
                return None
        return tuple(sorted(head for head, answer in answers.items() if answer))


def _bind(topology, replay):
    """Express an ordinary LSP program with the units of every LSP."""
    if isinstance(replay, MeshInstall):
        return replay
    program = replay.program
    ends = topology.graph.edge_destinations()
    pooled = bool(replay.synthetic_ingress)
    injected = dict(replay.injections)
    sources = [
        int(ends[path.edges[0]]) if pooled and path.edges else path.head
        for path in program.tunnels
    ]
    units = [0] * len(sources)
    for source in dict.fromkeys(sources):
        group = [
            j
            for j, path in enumerate(program.tunnels)
            if sources[j] == source and path.edges
        ]
        weights = [program.tunnels[j].weight for j in group]
        if any(weights):
            shares = _shares(injected.pop(source, 0), weights)
            for j, share in zip(group, shares, strict=True):
                units[j] = share
    return _install(
        topology,
        None,
        program,
        sources,
        units,
        tuple(injected.items()),
        sum(count for _, count in replay.injections),
        (0,) * len(sources),
    )


def bind_captured(topology, row, native, mesh, ingress):
    """Express one claim of a controlled priority as an installation of its own.

    A claim without LSPs keeps its program and its injections.
    """
    program = native.program
    if program is None:
        return None
    if mesh is None or not program.tunnels:
        return ngc.ForwardingReplay(
            program,
            tuple((item.source, int(item.admitted)) for item in native.by_source),
            synthetic_ingress=ingress,
        )
    ends = topology.graph.edge_destinations()
    synthetic = len(topology.node_names)
    sources = [
        int(ends[path.edges[0]]) if path.edges and path.head >= synthetic else path.head
        for path in program.tunnels
    ]
    units = [int(flow.assigned) for flow in native.by_tunnel]
    left = {item.source: int(item.admitted) for item in native.by_source}
    for path, source, count in zip(program.tunnels, sources, units, strict=True):
        if count:
            # A policy with a shared ingress head reports that head as the source.
            left[source if source in left else path.head] -= count
    sets = {}
    return _install(
        topology,
        mesh,
        program,
        sources,
        units,
        tuple((source, count) for source, count in left.items() if count),
        int(native.admitted),
        tuple(
            sets.setdefault((path.head, path.destination), len(sets))
            for path in program.tunnels
        ),
        ("demands", row.demand, *row.branch, "destinations"),
    )


def _install(
    topology, mesh, program, sources, units, pending, injected, sets, place=("demands",)
):
    graph = topology.graph
    public = _program(topology, program, by_set=mesh is not None)
    groups = [[] for _ in range(max(sets, default=-1) + 1)]
    for path, tunnel, source, count, group in zip(
        program.tunnels, public.tunnels, sources, units, sets, strict=True
    ):
        edges = path.edges or ()
        groups[group].append(
            _Entry(
                tunnel,
                path.head,
                source,
                ngc.Path(graph, tuple((edge,) for edge in edges)) if edges else None,
                edges,
                count,
            )
        )
    return MeshInstall(
        mesh,
        place,
        public,
        tuple(dict.fromkeys(path.head for path in program.tunnels)),
        tuple(sorted({*sources, *(source for source, _ in pending)})),
        tuple(map(tuple, groups)),
        pending,
        injected,
        weighted=True,
    )


def unassigned_units(replay, offered):
    """Units of an offer that an ordinary row's forwarding could not send anywhere."""
    if isinstance(replay, MeshInstall):
        # Its delivery already counts the units without an LSP at their source.
        return 0
    return offered - sum(units for _, units in replay.injections)


def _redirect(replays, graph, allowed, repairs, switches):
    """Split the LSPs a head keeps once per set, not once per claimant."""
    amounts = [{} for _ in replays]
    withdrawn = [set() for _ in replays]
    if not repairs and not switches or allowed.all():
        return amounts, withdrawn
    by_set = defaultdict(list)
    for i, row in enumerate(replays):
        if not isinstance(row, MeshInstall):
            continue
        for group in row.entries:
            if group:
                first = group[0]
                by_set[
                    i if row.mesh is None else row.mesh,
                    first.head,
                    first.tunnel.destination,
                ].append((i, group))
    for claims in by_set.values():
        per_source = defaultdict(list)
        for j, entry in enumerate(claims[0][1]):
            if entry.path is not None:
                per_source[entry.source].append(j)
        for source, positions in per_source.items():
            entries = [claims[0][1][j] for j in positions]
            out, stuck = _withdrawn(
                graph, allowed, source in repairs, source in switches, entries
            )
            if not out:
                continue
            withdrawn_here = [positions[k] for k in sorted(out)]
            positions = [j for k, j in enumerate(positions) if k not in stuck]
            live = [j for j in positions if j not in withdrawn_here]
            remaining = [
                sum(group[j].assigned for j in positions) for _, group in claims
            ]
            for i, group in claims:
                amounts[i].update((group[j].tunnel.entry_id, 0) for j in positions)
                withdrawn[i].update(group[j].tunnel.entry_id for j in withdrawn_here)
            if live:
                weights = [claims[0][1][j].tunnel.weight for j in live]
                total = sum(remaining)
                split = (
                    _shares(total, weights)
                    if replays[claims[0][0]].weighted and any(weights)
                    else split_units(total, len(live))
                )
                for j, units in zip(live, split, strict=True):
                    for k, ((i, group), portion) in enumerate(
                        zip(claims, _shares(units, remaining), strict=True)
                    ):
                        amounts[i][group[j].tunnel.entry_id] = portion
                        remaining[k] -= portion
    return amounts, withdrawn


def _shares(total, weights):
    """Highest averages with exact comparisons and an address-ordered remainder."""
    whole = sum(weights)
    if not whole:
        # A zero-offer set can still install a layout. Its fixed plan
        # metadata belongs to its first claimant, not to every claimant.
        return (total, *((0,) * (len(weights) - 1)))
    amounts = [total * w // whole for w in weights]
    queue = [
        (-Fraction(w, amount + 1), i)
        for i, (w, amount) in enumerate(zip(weights, amounts, strict=True))
        if w
    ]
    heapify(queue)
    for _ in range(total - sum(amounts)):
        _, i = heappop(queue)
        amounts[i] += 1
        heappush(queue, (-Fraction(weights[i], amounts[i] + 1), i))
    return amounts


def _sets(topology, rows, demands, address, marks, laid):
    pools = {ingress.pair: ingress.key for ingress in topology._ingresses}
    declarations = {}
    members = defaultdict(list)
    choices = {}
    for i, (row, demand) in enumerate(zip(rows, demands, strict=True)):
        mesh = row.forwarding
        if not isinstance(mesh, Mesh) or i in laid:
            continue
        choices[i] = mesh_pairs(row, topology)
        declarations[mesh.name] = (mesh, demand)
        for group in choices[i]:
            for key in group:
                members[key].append(i)
    order = sorted(
        members,
        key=lambda key: (
            tuple(sorted(address(topology._public_names[i]) for i in key[1])),
            address(topology._public_names[key[2]]),
            address(key[0]),
        ),
    )
    sets = {}
    names = {}
    for key in order:
        name, sources, tail = key
        mesh, sample = declarations[name]
        owner = pools.get(key)
        head = (
            topology._native_nodes[sources[0]]
            if owner is None
            else topology.pool_heads[owner]
        )
        if owner is None or mesh.routing.support is None:
            config = sample.config
        else:
            if name not in names:
                names[name] = named_routes(topology, mesh, ("mesh", name))
            config = materialize_config(
                topology, names[name], sample.endpoints, mesh, owner
            )
        if marks is not None:
            config = te_config(config, marks)
        sets[key] = _Set(
            head, topology._native_nodes[tail], config, tuple(members[key])
        )
    return sets, choices


def controlled_sets(
    topology, rows, demands, address, mask, marks, marked_nodes, laid=frozenset()
):
    """Bind the physical sets and ingress alternatives of one native priority.

    `laid` positions already have their LSPs and need no set.
    """
    graph = topology.graph
    specs, choices = _sets(topology, rows, demands, address, marks, laid)
    ranks = {key: i for i, key in enumerate(specs)}
    sets = {}
    marked = set(marked_nodes)
    for key, spec in specs.items():
        routing = spec.config.routing
        if spec.tail in marked:
            # Every path ending at this tail crosses its terminal mark once.
            tail = graph.eligibility(
                excluded_edges=np.flatnonzero(graph.edge_destinations() == spec.tail)
            )
            if marks is not None:
                tail = ngc.Eligibility.intersect(marks, tail)
            routing = te_config(spec.config, tail).routing
        assert isinstance(routing, (ngc.DistributedTE, ngc.CentralizedTE))
        # Core intersects this eligibility with those of the attached claims.
        sets[ranks[key]] = ngc.LspSet(spec.head, spec.tail, routing, eligibility=mask)
    ingress_by_head = defaultdict(list)
    if topology._ingresses:
        for i, ref in enumerate(topology.edge_refs):
            if isinstance(ref, SyntheticIngress):
                ingress_by_head[int(graph.edge_sources()[i])].append(i)
    bindings = {}
    for j, groups in choices.items():
        allowed = {
            topology._native_nodes[source]: tuple(ranks[key] for key in group)
            for group in groups
            for source in group[0][1]
        }
        ingress = tuple(
            dict.fromkeys(
                edge
                for group in groups
                for key in group
                for edge in ingress_by_head[specs[key].head]
            )
        )
        bindings[j] = allowed, ingress
    return sets, bindings, specs


def _set_masks(topology, mask, sets, restrictions):
    """Keep only the graph elements allowed by every claim on a shared set."""
    masks = {((), ()): mask}
    result = {}
    for key, spec in sets.items():
        nodes = tuple(sorted({node for i in spec.rows for node in restrictions[i][0]}))
        edges = tuple(sorted({edge for i in spec.rows for edge in restrictions[i][1]}))
        excluded = nodes, edges
        if excluded not in masks:
            masks[excluded] = topology._routing_mask(mask, *excluded)
        result[key] = masks[excluded]
    return result


def controlled_design_error(
    error, topology, specs, bindings, mask, eligible, policies, requested
):
    """Translate Core's capture-only limit without planning a second installation."""
    hit = fullmatch(r"LSP set (\d+) design demand does not fit TunnelPlan", str(error))
    if hit is None or int(hit[1]) >= len(specs):
        return None
    rank = int(hit[1])
    ranked_specs = tuple(specs.items())
    graph = topology.graph
    offsets, ends = graph.outgoing_offsets(), graph.edge_destinations()
    reachable = {}

    def reaches_tail(index):
        if index in reachable:
            return reachable[index]
        _, spec = ranked_specs[index]
        allowed = mask
        excluded = set()
        routing = spec.config.routing
        if isinstance(routing, ngc.CentralizedTE) and routing.support is not None:
            kept = np.zeros(graph.num_edges(), dtype=np.bool_)
            kept[routing.support.via_edges()] = True
            excluded.update(map(int, np.flatnonzero(~kept)))
        for j in spec.rows:
            allowed = ngc.Eligibility.intersect(allowed, eligible[j])
            attached, ingress = bindings[j]
            if index not in attached.get(spec.head, ()):
                keep = set(ingress)
                excluded.update(
                    edge
                    for edge in range(
                        int(offsets[spec.head]), int(offsets[spec.head + 1])
                    )
                    if edge not in keep
                    or index not in attached.get(int(ends[edge]), ())
                )
        if excluded:
            allowed = ngc.Eligibility.intersect(
                allowed, graph.eligibility(excluded_edges=sorted(excluded))
            )
        nodes = allowed.node_allowed()
        live = False
        if nodes[spec.head] and nodes[spec.tail]:
            costs = ngc.spf(
                graph,
                spec.tail,
                ngc.SpfOptions(ngc.Direction.REVERSE, eligibility=allowed),
            ).costs
            assert costs is not None
            live = int(costs[spec.head]) != ngc.UNREACHABLE
        reachable[index] = live
        return live

    (name, sources, tail), spec = ranked_specs[rank]
    total = 0
    for j in spec.rows:
        attached, _ = bindings[j]
        nodes = eligible[j].node_allowed()
        live = tuple(
            source
            for source, ranks in sorted(attached.items())
            if nodes[source] and any(map(reaches_tail, ranks))
        )
        members = tuple(source for source in live if rank in attached[source])
        if not members:
            continue
        routing = policies[j][0].routing
        rule = (
            routing.source_allocation
            if isinstance(routing, ngc.CentralizedTE)
            else ngc.SourceAllocation.EQUAL
        )
        ask = requested[j]
        if rule == ngc.SourceAllocation.OPTIMIZED:
            total += ask
            continue
        # Mesh declarations rule out weighted source allocation.
        assert rule == ngc.SourceAllocation.EQUAL
        shares = split_units(ask, len(live))
        total += sum(
            share
            for source, share in zip(live, shares, strict=True)
            if source in members
        )

    maximum = (1 << 63) - 1
    assert total > maximum, (rank, total)
    names = topology._public_names
    heads = ", ".join(repr(names[s]) for s in sources)
    q = Fraction(topology.q)
    return UnitRangeError(
        ("meshes", name, "sources", *(names[s] for s in sources), "tail", names[tail]),
        f"LSP set {name!r} from {heads} to {names[tail]!r} has a total design of "
        f"{total} units, exceeding the bound "
        f"of {maximum} units (2^63 - 1) for outputs that read the captured installation. "
        "Placement and other outputs are still available",
        total * q,
        q,
        total,
    )


def _widest(graph, mask, available, sources, targets):
    """Maximum bottleneck of any single eligible path."""
    queue = [(-(1 << 62), i) for i in sources if mask.node_allowed()[i]]
    heapify(queue)
    allowed = mask.edge_allowed()
    ends = graph.edge_destinations()
    starts = graph.edge_sources()
    neighbors = {}
    for edge, start in enumerate(starts.tolist()):
        if allowed[edge] and available[edge]:
            neighbors.setdefault(start, []).append(
                (int(ends[edge]), int(available[edge]))
            )
    seen = set()
    while queue:
        negative, node = heappop(queue)
        if node in seen:
            continue
        if node in targets:
            return -negative
        seen.add(node)
        for end, cap in neighbors.get(node, ()):
            if end not in seen:
                heappush(queue, (-min(cap, -negative), end))
    return 0


def _native_setup(spec, ledger, mask, amount, reserve, design=None):
    owner = spec.policy(ledger, mask)
    if reserve:
        return owner, native_forwarding(
            owner.replace, amount, design_demand=design, outputs=_SETUP
        )
    try:
        return None, native_forwarding(
            owner.evaluate, amount, design_demand=design, outputs=_SETUP
        )
    finally:
        owner.remove()


def _attributed(
    topology,
    sets,
    setup,
    allocations,
    count,
    lossy,
    want_plan,
    *,
    separate_design=False,
):
    per_row = [[] for _ in range(count)]
    plans = [[] for _ in range(count)]
    pending = [{} for _ in range(count)]
    holds = [None] * count
    next_entry = [0] * count
    graph = topology.graph
    graph_targets = graph.edge_destinations()
    for key, spec in sets.items():
        native = setup[key]
        original = _program(topology, native.program)
        amounts = [allocations[key].get(i, 0) for i in spec.rows]
        remaining = list(amounts)
        entry_groups = [[] for _ in amounts]
        entry_id = max(next_entry[i] for i in spec.rows)
        design = _plan(topology, native.plan, native.program) if want_plan else None
        total_reserved = [0] * len(amounts)
        total_planned = [0] * len(amounts)
        paths = native.program.tunnels
        volume = sum(amounts)
        wide = lossy and not spec.reserving and volume >= LIMIT
        weights = tuple(path.weight if path.edges is not None else 0 for path in paths)
        assigned = (
            _shares(volume, weights)
            if wide and any(weights)
            else tuple(flow.assigned for flow in native.by_tunnel)
        )
        for path, tunnel, units in zip(paths, original.tunnels, assigned, strict=True):
            edges = path.edges or ()
            route = ngc.Path(graph, tuple((edge,) for edge in edges)) if edges else None
            source = (
                int(graph_targets[edges[0]])
                if edges and path.head >= len(topology.node_names)
                else path.head
            )
            if lossy and spec.reserving and not separate_design:
                parts = _shares(path.requested_bandwidth, remaining)
            else:
                parts = _shares(units, remaining)
            requested = _shares(path.requested_bandwidth, amounts)
            reserved = _shares(path.reserved_bandwidth, amounts)
            planned = _shares(path.planned_bandwidth, amounts)
            for j, (i, units) in enumerate(zip(spec.rows, parts, strict=True)):
                remaining[j] -= units
                total_reserved[j] += reserved[j]
                total_planned[j] += planned[j]
                if reserved[j]:
                    if holds[i] is None:
                        holds[i] = np.zeros(graph.num_edges(), dtype=np.int64)
                    for edge in edges:
                        holds[i][edge] += reserved[j]
                if not route and units:
                    pending[i][source] = pending[i].get(source, 0) + units
                entry_groups[j].append(
                    _Entry(
                        replace(
                            tunnel,
                            entry_id=entry_id,
                            destination=topology._public_nodes[spec.tail],
                            requested_bandwidth=requested[j],
                            reserved_bandwidth=reserved[j],
                            planned_bandwidth=planned[j],
                        ),
                        path.head,
                        source,
                        route,
                        edges,
                        units if route else 0,
                    )
                )
            entry_id += 1
        costs = _shares(0 if design is None else design.total_tunnel_cost or 0, amounts)
        for j, i in enumerate(spec.rows):
            next_entry[i] = entry_id
            if remaining[j]:
                pending[i][spec.head] = pending[i].get(spec.head, 0) + remaining[j]
            per_row[i].append(tuple(entry_groups[j]))
            if design is not None:
                plans[i].append(
                    replace(
                        design,
                        design_demand=design.design_demand
                        if separate_design
                        else amounts[j],
                        design_by_head=design.design_by_head
                        if separate_design
                        else tuple(
                            (node, amounts[j]) for node, _ in design.design_by_head
                        ),
                        total_reserved_bandwidth=total_reserved[j],
                        total_planned_bandwidth=None
                        if design.total_planned_bandwidth is None
                        else total_planned[j],
                        total_tunnel_cost=None
                        if design.total_tunnel_cost is None
                        else costs[j],
                    )
                )
    return per_row, plans, pending, holds


def _merge_plans(plans):
    if not plans:
        return None
    if len(plans) == 1:
        return plans[0]
    first = plans[0]
    if any(plan.tunnels_per_head != first.tunnels_per_head for plan in plans):
        return None
    design = defaultdict(int)
    for plan in plans:
        for head, amount in plan.design_by_head:
            design[head] += amount

    def add(name):
        values = tuple(getattr(plan, name) for plan in plans)
        return None if any(value is None for value in values) else sum(values)

    def common(name):
        value = getattr(first, name)
        return value if all(getattr(plan, name) == value for plan in plans) else None

    return replace(
        first,
        design_demand=add("design_demand"),
        design_by_head=tuple(design.items()),
        heads_with_capacity=None
        if first.heads_with_capacity is None
        else tuple(
            dict.fromkeys(
                head for plan in plans for head in plan.heads_with_capacity or ()
            )
        ),
        insufficient_resolution=(
            None
            if first.insufficient_resolution is None
            else any(plan.insufficient_resolution for plan in plans)
        ),
        total_reserved_bandwidth=add("total_reserved_bandwidth"),
        max_fractional_bandwidth_per_tunnel=common(
            "max_fractional_bandwidth_per_tunnel"
        ),
        max_bandwidth_per_tunnel=common("max_bandwidth_per_tunnel"),
        planned_bandwidth_per_tunnel=common("planned_bandwidth_per_tunnel"),
        total_planned_bandwidth=add("total_planned_bandwidth"),
        total_tunnel_cost=add("total_tunnel_cost"),
        headroom_penalty=add("headroom_penalty"),
        max_lossless_offer=add("max_lossless_offer"),
    )


def controlled_plan(topology, row, bindings, plans, mesh):
    """Project native plan metadata and the claim's attribution without new setup."""
    set_ids = sorted({rank for ranks in bindings.values() for rank in ranks})
    values = [_plan(topology, plans[rank], None) for rank in set_ids]
    plan = _merge_plans(values)
    if plan is None:
        return None
    physical_cost = plan.total_tunnel_cost
    if physical_cost is not None and row.program is not None:
        costs = topology.graph.edge_costs()
        physical_cost -= sum(
            int(costs[edge])
            for tunnel in row.program.tunnels
            for edge in tunnel.edges or ()
            if not isinstance(topology.edge_refs[edge], DirectedLink)
        )
    return replace(
        plan,
        total_tunnel_cost=physical_cost,
        total_reserved_bandwidth=(
            sum(int(flow.assigned) for flow in row.by_tunnel)
            if isinstance(mesh.routing, DistributedTE)
            else 0
        ),
    )


def place(
    topology,
    rows,
    demands,
    entries,
    asks,
    address,
    mask,
    available,
    unreserved,
    opts,
    outputs,
    as_replay,
    remove_policies,
    *,
    keep_holds,
    capacity_design=None,
    marks=None,
    marked_nodes=(),
    laid=frozenset(),
):
    """Install uncontrolled offers or evaluate one separately sized capacity pair.

    `laid` positions already have their LSPs, so they are placed like ordinary rows.
    """
    graph = topology.graph
    sets, choices = _sets(topology, rows, demands, address, marks, laid)
    restrictions = tuple(demand._restrictions for demand in demands)
    set_masks = _set_masks(topology, mask, sets, restrictions)
    row_masks = tuple(
        topology._routing_mask(eligible, *excluded)
        for (_, eligible, _), excluded in zip(entries, restrictions, strict=True)
    )
    lossy = rows[0].forwarding.admission == "none"
    ordinary = [i for i in range(len(rows)) if i not in choices]
    plans_around_mesh = bool(ordinary) and any(
        not spec.reserving for spec in sets.values()
    )
    diagnostics = {}
    limits = None
    layouts = {}
    marked_tails = {topology._public_nodes[node] for node in marked_nodes}
    marked_edges = None if marks is None else ~marks.edge_allowed()
    clear_masks = {}
    probes = {}
    clear_caps = {}

    def probe(key, amount, *, clear=False):
        """Return carried units, crossings and total metric for a candidate set."""
        if not amount:
            return (0, 0, 0)
        cache_key = key, amount, clear
        if cache_key not in probes:
            eligible = set_masks[key] if not clear else clear_masks[key]
            entry = ngc.FlowLedger(graph, available, reservation_baseline=unreserved)
            _, result = _native_setup(sets[key], entry, eligible, amount, False)
            # A set already has one absorbing tail. Its address contributes
            # exactly one mark per delivered unit, without changing its layout.
            crossings = result.delivered if key[2] in marked_tails else 0
            cost = 0
            for tunnel, traffic in zip(
                result.program.tunnels, result.by_tunnel, strict=True
            ):
                if tunnel.edges and traffic.delivered:
                    if marked_edges is not None:
                        crossings += traffic.delivered * sum(
                            int(marked_edges[e]) for e in tunnel.edges
                        )
                    cost += traffic.delivered * tunnel.path_cost
            probes[cache_key] = result.delivered, crossings, cost
        return probes[cache_key]

    def clear_capacity(key):
        if key not in clear_caps:
            if key[2] in marked_tails:
                clear_caps[key] = 0
                return 0
            assert limits is not None
            if marks is None:
                clear_masks[key] = set_masks[key]
                clear_caps[key] = limits[key]
                return limits[key]
            spec = sets[key]
            eligible = ngc.Eligibility.intersect(set_masks[key], marks)
            clear_masks[key] = eligible
            high = min(
                limits[key],
                spec.config.routing.tunnel_count.per_head
                * _widest(
                    graph,
                    eligible,
                    np.minimum(available, unreserved) if spec.reserving else available,
                    (spec.head,),
                    {spec.tail},
                ),
            )
            # At a fixed count a design that is too large may install no
            # tunnel at all. Find a design the clear set can actually carry.
            low = 0
            while low < high:
                amount = (low + high + 1) // 2
                if probe(key, amount, clear=True)[0] == amount:
                    low = amount
                else:
                    high = amount - 1
            clear_caps[key] = low
        return clear_caps[key]

    def allocation(vector, order):
        nonlocal limits
        allocations = {key: {} for key in sets}
        if limits is None and any(
            len(group) > 1 for value in choices.values() for group in value
        ):
            # Combined destinations remain one claim. Prefer a tail that can
            # fit the outstanding share, otherwise spill to the remaining tails.
            limits = {}
            entry = ngc.FlowLedger(graph, available, reservation_baseline=unreserved)
            for key, spec in sets.items():
                routing = spec.config.routing
                limit = routing.tunnel_count.per_head * _widest(
                    graph,
                    set_masks[key],
                    np.minimum(available, unreserved) if spec.reserving else available,
                    (spec.head,),
                    {spec.tail},
                )
                if limit:
                    owner = ngc.FlowPolicy(
                        entry,
                        (spec.head,),
                        (spec.tail,),
                        ngc.FlowPolicyConfig(
                            routing=ngc.CentralizedTE(
                                source_allocation=ngc.SourceAllocation.OPTIMIZED,
                                support=routing.support
                                if isinstance(routing, ngc.CentralizedTE)
                                else None,
                            )
                        ),
                        set_masks[key],
                    )
                    limit = min(limit, owner.evaluate(float("inf")).delivered)
                    owner.remove()
                limits[key] = limit
        free = None if limits is None else limits.copy()
        requests = [
            (i, group, units)
            for i in order
            if i in choices
            for group, units in zip(
                choices[i], split_units(vector[i], len(choices[i])), strict=True
            )
        ]
        for i, group, rest in sorted(requests, key=lambda row: len(row[1])):
            if len(group) == 1:
                allocations[group[0]][i] = rest
                if free is not None:
                    free[group[0]] -= rest
                continue
            assert free is not None and limits is not None
            candidates = sorted(group, key=lambda key: -free[key])
            if marks is not None or any(key[2] in marked_tails for key in group):
                samples = [probe(key, min(rest, max(0, free[key]))) for key in group]
                if any(crossings for _, crossings, _ in samples):
                    clear_offers = {}
                    protected = {}
                    for key in candidates:
                        booked = limits[key] - free[key]
                        units = min(rest, max(0, clear_capacity(key) - booked))
                        if units:
                            _, _, cost = probe(key, units, clear=True)
                            clear_offers[key] = (Fraction(cost, units), units)
                    for key in sorted(
                        clear_offers, key=lambda k, offers=clear_offers: offers[k][0]
                    ):
                        _, maximum = clear_offers[key]
                        units = min(rest, maximum)
                        if not units:
                            break
                        allocations[key][i] = units
                        free[key] -= units
                        rest -= units
                        _, _, cost = probe(key, units, clear=True)
                        protected[key] = units, cost

                    def spill_score(key, protected=protected, rest=rest):
                        clear_units, clear_cost = protected.get(key, (0, 0))
                        units = min(rest, max(0, free[key]))
                        delivered, crossings, cost = probe(key, clear_units + units)
                        extra = delivered - clear_units
                        if not units or extra <= 0:
                            return True, Fraction(), Fraction()
                        return (
                            False,
                            Fraction(crossings, extra),
                            Fraction(cost - clear_cost, extra),
                        )

                    candidates.sort(key=spill_score)
            for key in candidates:
                units = min(rest, max(0, free[key]))
                allocations[key][i] = allocations[key].get(i, 0) + units
                free[key] -= units
                rest -= units
            allocations[candidates[0]][i] += rest
            free[candidates[0]] -= rest
        return allocations

    def trial(vector, order, *, retain=False):
        entry = ngc.FlowLedger(graph, available, reservation_baseline=unreserved)
        ledger = ngc.FlowLedger(graph, available, reservation_baseline=unreserved)
        owners = []
        try:
            allocations = allocation(vector, order)
            designs = (
                allocation((capacity_design,), order)
                if capacity_design is not None and capacity_design != float("inf")
                else None
            )
            setup = {}
            loads = defaultdict(int)
            for key, spec in sets.items():
                amount = sum(allocations[key].values())
                design = (
                    capacity_design if designs is None else sum(designs[key].values())
                )
                if not lossy and amount >= LIMIT:
                    # Every admitted unit needs at least one physical hop and
                    # the whole graph's directed capacities sum to less.
                    return None
                if spec.reserving and amount >= LIMIT:
                    name, sources, tail = key
                    nodes = topology._public_names
                    q = Fraction(topology.q)
                    raise UnitRangeError(
                        (
                            "meshes",
                            name,
                            "sources",
                            *(nodes[i] for i in sources),
                            "tail",
                            nodes[tail],
                        ),
                        f"reserving LSP set design reaches the units bound (2^62 units) "
                        f"at {amount} units. Reduce the offer or use a coarser resolution",
                        amount * q,
                        q,
                        amount,
                    )
                cached, native = layouts.get(key, (-1, None))
                if spec.reserving:
                    owner, native = _native_setup(
                        spec, ledger, set_masks[key], amount, True, design
                    )
                    owners.append(owner)
                elif cached != amount:
                    # The widest possible layout is already reached below
                    # the native scalar bound. Split a wider original offer
                    # over that layout at attribution time.
                    _, native = _native_setup(
                        spec,
                        entry,
                        set_masks[key],
                        min(amount, LIMIT - 1),
                        False,
                        design,
                    )
                    layouts[key] = amount, native
                setup[key] = native
                if not lossy and (
                    native.admitted != amount
                    or (
                        spec.reserving
                        and capacity_design is None
                        and sum(t.reserved_bandwidth for t in native.program.tunnels)
                        != amount
                    )
                ):
                    for i, units in allocations[key].items():
                        if units:
                            diagnostics[i] = native.termination
                    return None
                if not lossy:
                    for tunnel, traffic in zip(
                        native.program.tunnels, native.by_tunnel, strict=True
                    ):
                        for edge in tunnel.edges or ():
                            loads[edge] += traffic.assigned
                            if loads[edge] > available[edge]:
                                return None
            fragments, plans, pending, holds = _attributed(
                topology,
                sets,
                setup,
                allocations,
                len(rows),
                lossy,
                retain and outputs.plan,
                separate_design=capacity_design is not None,
            )
            mesh_programs = {}
            for i, groups in enumerate(fragments):
                if i not in choices:
                    continue
                all_entries = tuple(t for group in groups for t in group)
                node_refs = tuple(
                    dict.fromkeys(
                        _program(topology, setup[key].program).sources[0]
                        for group in choices[i]
                        for key in group
                    )
                )
                mesh_programs[i] = MeshInstall(
                    rows[i].forwarding.name,
                    ("demands", rows[i].demand, *rows[i].branch, "destinations"),
                    Program._create(
                        node_refs,
                        rows[i].flow.destinations,
                        None,
                        tuple(entry.tunnel for entry in all_entries),
                    ),
                    tuple(
                        dict.fromkeys(
                            sets[key].head for group in choices[i] for key in group
                        )
                    ),
                    tuple(
                        sorted(
                            topology.node_id_by_name[node]
                            for node in demands[i].endpoints.sources
                        )
                    ),
                    tuple(groups),
                    tuple(pending[i].items()),
                    vector[i],
                )
            ordinary_ledger = ledger
            if plans_around_mesh:
                # Account for the mesh traffic without turning T2 plans into holds.
                # The final lossy delivery still shares links across all rows.
                left = available.copy()
                if lossy:
                    mesh_delivery = deliver(
                        topology,
                        tuple(mesh_programs.values()),
                        mask,
                        available,
                        range(graph.num_nodes()),
                        (),
                    )
                    for reading in mesh_delivery:
                        for edge, units in reading.edge_flows:
                            left[edge] -= units
                else:
                    for edge, units in loads.items():
                        left[edge] -= units
                ordinary_ledger = ngc.FlowLedger(
                    graph, left, reservation_baseline=ledger.unreserved()
                )
            normal = {}
            for i in order:
                if i not in ordinary:
                    continue
                config, _, _ = entries[i]
                sources, targets = demands[i]._native_endpoints
                owner = ngc.FlowPolicy(
                    ordinary_ledger, sources, targets, config, row_masks[i]
                )
                owners.append(owner)
                native = (owner.evaluate if lossy else owner.replace)(
                    vector[i], outputs=opts
                )
                if not lossy and native.admitted != vector[i]:
                    diagnostics[i] = native.termination
                    return None
                normal[i] = native
            replays = tuple(
                mesh_programs[i]
                if i in mesh_programs
                else as_replay(i, normal[i], vector[i])
                for i in range(len(rows))
            )
            results = deliver(
                topology,
                replays,
                mask,
                available,
                range(graph.num_nodes()),
                (),
                lossy=lossy,
            )
            if not lossy and any(
                result.delivered != vector[i] for i, result in enumerate(results)
            ):
                return None
            return (
                replays,
                results,
                normal,
                plans,
                holds,
                ledger.reserved() if keep_holds else None,
            )
        finally:
            remove_policies(owners)

    order = tuple(range(len(rows)))
    if lossy:
        accepted = asks
        installed = trial(asks, order, retain=True)
    else:
        # Only an independent capacity pair uses a design separate from the
        # traffic amount. Keep its scalar fit query out of priority admission.
        assert capacity_design is not None and len(asks) == 1
        low, high = 0, asks[0] + 1
        installed = trial(asks, order, retain=True)
        if installed is None:
            installed = trial((0,), order, retain=True)
            while low + 1 < high:
                middle = (low + high) // 2
                fitting = trial((middle,), order, retain=True)
                if fitting is None:
                    high = middle
                else:
                    low, installed = middle, fitting
            accepted = (low,)
        else:
            accepted = asks
    assert installed is not None
    replays, results, normal, plans, holds, reserved = installed
    carried = np.zeros_like(available)
    for result in results:
        for edge, units in result.edge_flows:
            carried[edge] += units
    snapshot = available - carried
    draws = []
    for i, result in enumerate(results):
        native = normal.get(i)
        pending = 0 if i in choices else unassigned_units(replays[i], accepted[i])
        termination = (
            Termination.COMPLETE
            if accepted[i] == asks[i]
            else diagnostics.get(i, Termination.EXHAUSTED)
        )
        draws.append(
            _Draw(
                asks[i],
                accepted[i],
                int(termination),
                native,
                result,
                pending,
                demands[i],
                snapshot=snapshot,
                mesh_plan=_merge_plans(plans[i]),
                mesh_reservations=holds[i],
                mesh_program=replays[i].program if i in choices else None,
            )
        )
    return draws, tuple(replays), carried, reserved
