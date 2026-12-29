"""Install mesh LSP sets and carry separate demand claims on them."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import cached_property
from heapq import heapify, heappop, heappush
from types import MappingProxyType
from typing import NamedTuple

import netgraph_core as ngc
import numpy as np
from netlab_model import address_order, lsp_units

from ngraph._errors import InputError, InputPath, UnitRangeError
from ngraph.analysis._table_replay import shares
from ngraph.analysis.demands import materialize_config, mesh_pairs, named_routes
from ngraph.analysis.flow_results import Program, Tunnel, TunnelPlan
from ngraph.analysis.last_resort import te_config
from ngraph.analysis.placement_values import (
    _Draw,
    _node,
    _plan,
    _program,
    synthetic_cost,
)
from ngraph.analysis.states import native_forwarding
from ngraph.analysis.units import split_units
from ngraph.model._typed_network import SyntheticIngress
from ngraph.model.demand import DistributedTE, Mesh
from ngraph.results import Termination
from ngraph.utils.values import LIMIT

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


class _Placed(NamedTuple):
    """The LSPs of a set that was laid before, whose plan the caller has."""

    program: ngc.ForwardingProgram
    plan: None = None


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


class _Part(NamedTuple):
    """The units of one row on one LSP set: a stretch of what all rows send over it."""

    paths: tuple[tuple[int, ...], ...]
    """The links of each LSP that takes part. Empty if it has no path and its share waits."""
    first: int
    units: int

    def shares(self):
        return zip(
            self.paths, lsp_units(self.first, self.units, len(self.paths)), strict=True
        )


@dataclass(frozen=True)
class WholeDelivery:
    """The delivery of a row that crosses no overfull link, so it loses nothing on links.

    It has no readings by source or by LSP. A row that must report them is a `MeshInstall`.
    """

    injected: int
    parts: tuple[_Part, ...]
    edge_drops = ()

    @cached_property
    def delivered(self) -> int:
        return sum(
            part.units
            if all(part.paths)
            else sum(units for path, units in part.shares() if path)
            for part in self.parts
            if part.paths
        )

    @property
    def source_drops(self) -> int:
        return self.injected - self.delivered

    @cached_property
    def edge_flows(self) -> tuple[tuple[int, int], ...]:
        flows: dict[int, int] = defaultdict(int)
        _add_loads(flows, self.parts)
        return tuple(sorted((edge, units) for edge, units in flows.items() if units))


def _add_loads(loads, parts, sign=1):
    for part in parts:
        for path, units in part.shares():
            for edge in path:
                loads[edge] += sign * units


@dataclass(frozen=True)
class _Rendered:
    pieces: tuple[tuple[ngc.ForwardingReplay, tuple[_Entry, ...]], ...]
    states: tuple[str, ...]
    crossing: tuple[int, int] | None

    def read(self, results, installed, replaying, topology, carried_edges):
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
                units,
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
        render.read(results, row, replaying, topology, carried_edges)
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
            shares = _claims(injected.pop(source, 0), weights)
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
            weights = [entry.tunnel.weight for entry in entries]
            weighted = replays[claims[0][0]].weighted and len(set(weights)) > 1
            first = 0
            for i, group in claims:
                amounts[i].update((group[j].tunnel.entry_id, 0) for j in positions)
                withdrawn[i].update(group[j].tunnel.entry_id for j in withdrawn_here)
                if not live:
                    continue
                total = sum(group[j].assigned for j in positions)
                split = (
                    shares(total, [group[j].tunnel.weight for j in live])
                    if weighted
                    else lsp_units(first, total, len(live))
                )
                first += total
                for j, units in zip(live, split, strict=True):
                    amounts[i][group[j].tunnel.entry_id] = units
    return amounts, withdrawn


def _claims(total, weights):
    if len(weights) == 1:
        return [total]
    if any(weights):
        return shares(total, weights)
    # A zero-offer set can still install a layout. Its fixed plan
    # metadata belongs to its first claimant, not to every claimant.
    return [total, *([0] * (len(weights) - 1))]


def _sets(topology, rows, demands, marks):
    pools = {ingress.pair: ingress.key for ingress in topology._ingresses}
    declarations = {}
    members = defaultdict(list)
    choices = {}
    for i, (row, demand) in enumerate(zip(rows, demands, strict=True)):
        mesh = row.forwarding
        if not isinstance(mesh, Mesh):
            continue
        choices[i] = mesh_pairs(row, topology)
        declarations[mesh.name] = (mesh, demand)
        for group in choices[i]:
            for key in group:
                members[key].append(i)

    def turn(key):
        """The LSPs of controllers are laid by mesh, head and tail, others by head and tail."""
        name, heads, tail = key
        ends = (
            tuple(sorted(address_order(topology._public_names[i]) for i in heads)),
            address_order(topology._public_names[tail]),
        )
        mesh = address_order(name)
        reserving = isinstance(declarations[name][1].config.routing, ngc.DistributedTE)
        return (0, *ends, mesh) if reserving else (1, mesh, *ends)

    order = sorted(members, key=turn)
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
    topology,
    rows,
    demands,
    asks,
    mask,
    capacities,
    marks,
    marked_nodes,
    laid: Mapping[tuple, ngc.ForwardingProgram] = MappingProxyType({}),
):
    """Bind the physical sets and ingress alternatives of one native priority.

    `laid` has the LSPs of the sets that are laid already. `designs` holds what a
    controller plans for if some row has several tails: it then plans every row once.
    Admission may still use the LSPs to the other tails, which are laid for no demand.
    `parts` has what each other row asks, and for each of its heads the sets to choose among.
    """
    graph = topology.graph
    specs, choices = _sets(topology, rows, demands, marks)
    ranks = {key: i for i, key in enumerate(specs)}
    sets = {}
    marked = set(marked_nodes)
    restrictions = tuple(demand._restrictions for demand in demands)
    set_masks = _set_masks(topology, mask, specs, restrictions)
    for key, spec in specs.items():
        eligible = set_masks[key]
        routing = spec.config.routing
        if key in laid:
            sets[ranks[key]] = ngc.LspSet(
                spec.head, spec.tail, ngc.Pinned(laid[key]), eligibility=eligible
            )
            continue
        if spec.tail in marked:
            # Every path ending at this tail crosses its terminal mark once.
            tail = graph.eligibility(
                excluded_edges=np.flatnonzero(graph.edge_destinations() == spec.tail)
            )
            if marks is not None:
                tail = ngc.Eligibility.intersect(marks, tail)
            routing = te_config(spec.config, tail).routing
        assert isinstance(routing, (ngc.DistributedTE, ngc.CentralizedTE))
        sets[ranks[key]] = ngc.LspSet(
            spec.head, spec.tail, routing, eligibility=eligible
        )
    ingress_by_head = defaultdict(list)
    if topology._ingresses:
        for i, ref in enumerate(topology.edge_refs):
            if isinstance(ref, SyntheticIngress):
                ingress_by_head[int(graph.edge_sources()[i])].append(i)
    parts = [
        (asks[i], [[ranks[key] for key in group] for group in groups])
        for i, groups in choices.items()
        if not any(key in laid for group in groups for key in group)
    ]
    designs = {}
    if any(len(group) > 1 for groups in choices.values() for group in groups):
        everything = np.ones(graph.num_edges(), dtype=np.int64)
        # Admission divides a row among those of its heads that reach a tail.
        reached = {
            key
            for key, spec in specs.items()
            if _widest(graph, set_masks[key], everything, (spec.head,), {spec.tail})
        }
        allocations = _allocations(
            topology,
            specs,
            {
                i: live
                for i, groups in choices.items()
                if (live := [g for g in groups if not reached.isdisjoint(g)])
                and not any(key in laid for group in groups for key in group)
            },
            asks,
            set_masks,
            capacities,
            marks,
            marked_nodes,
        )
        designs = {
            ranks[key]: min(sum(units.values()), LIMIT - 1)
            for key, units in allocations.items()
            if not specs[key].reserving and key not in laid
        }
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
    return sets, bindings, specs, designs, parts


def lay_paths(
    topology, rows, demands, asks, mask, available, plannable, marks, marked_nodes
):
    """Lay the LSPs of controllers as `place_priority` does for claims of `asks`.

    Every row must use one LSP set, and `asks` add up to less than 2^62. Return the LSPs of each set and what their plans leave.
    Not known is what the traffic leaves, for which the claims must be admitted.
    """
    sets, _, specs, _, _ = controlled_sets(
        topology,
        rows,
        demands,
        asks,
        mask,
        (available, available, plannable),
        marks,
        marked_nodes,
    )
    placed = native_forwarding(
        ngc.place_lsp_sets,
        topology.graph,
        sets,
        {
            rank: sum(asks[i] for i in spec.rows)
            for rank, spec in enumerate(specs.values())
        },
        service=available,
        plannable=plannable,
    )
    programs = (row.program for row in placed.sets.values())
    return dict(zip(specs, programs, strict=True)), placed.plannable.copy()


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


def _native_setup(spec, ledger, mask, amount, reserve):
    owner = spec.policy(ledger, mask)
    if reserve:
        return owner, native_forwarding(owner.replace, amount, outputs=_SETUP)
    try:
        return None, native_forwarding(owner.evaluate, amount, outputs=_SETUP)
    finally:
        owner.remove()


def _lay(topology, sets, allocations, masks, available, plannable):
    """Lay the LSPs of all controllers of a priority together, and return what they leave."""
    keys = [key for key, spec in sets.items() if not spec.reserving]
    if not keys:
        return {}, plannable.copy()
    amounts = [sum(allocations[key].values()) for key in keys]
    placed = native_forwarding(
        ngc.place_lsp_sets,
        topology.graph,
        {
            i: ngc.LspSet(
                sets[key].head,
                sets[key].tail,
                sets[key].config.routing,
                eligibility=masks[key],
            )
            for i, key in enumerate(keys)
        },
        # A share of a wider design is wider than every link too.
        {i: min(amount, LIMIT - 1) for i, amount in enumerate(amounts)},
        service=available,
        plannable=plannable,
    )
    return dict(zip(keys, placed.sets.values(), strict=True)), placed.plannable.copy()


def _parts(sets, setup, allocations, count):
    """What each row sends over the LSPs of its sets."""
    parts = [[] for _ in range(count)]
    for key, spec in sets.items():
        # A reserving LSP without a path keeps its share, which waits at the head.
        paths = tuple(
            lsp.edges or ()
            for lsp in setup[key].program.tunnels
            if spec.reserving or lsp.edges is not None
        )
        first = 0
        for i in spec.rows:
            units = allocations[key].get(i, 0)
            parts[i].append(_Part(paths, first, units))
            first += units
    return [tuple(row) for row in parts]


def _overfull(parts, available):
    """The load of every link if nothing is lost, and the rows that cross an overfull one.

    What arrives at a link is at most this load, so a link that has room for it loses
    nothing, and the other rows arrive whole. They take no capacity of an overfull link.
    """
    loads = [0] * len(available)
    for row in parts:
        _add_loads(loads, row)
    full = {
        edge
        for edge, (units, room) in enumerate(
            zip(loads, available.tolist(), strict=True)
        )
        if units > room
    }
    crossing = {
        i
        for i, row in enumerate(parts)
        if full
        and any(
            units and not full.isdisjoint(path)
            for part in row
            for path, units in part.shares()
        )
    }
    return loads, crossing


def _reservations(topology, sets, setup, allocations, count):
    """What each row holds on every link, and in total by LSP set."""
    holds = [None] * count
    totals = defaultdict(int)
    for key, spec in sets.items():
        if not spec.reserving:
            continue
        amounts = [allocations[key].get(i, 0) for i in spec.rows]
        for lsp in setup[key].program.tunnels:
            for i, units in zip(
                spec.rows, _claims(lsp.reserved_bandwidth, amounts), strict=True
            ):
                if not units:
                    continue
                totals[key, i] += units
                if holds[i] is None:
                    holds[i] = np.zeros(topology.graph.num_edges(), dtype=np.int64)
                for edge in lsp.edges or ():
                    holds[i][edge] += units
    return holds, totals


def _set_plans(topology, sets, setup, allocations, totals, count):
    plans = [[] for _ in range(count)]
    for key, spec in sets.items():
        native = setup[key]
        if native.plan is None:
            continue
        units = sum(allocations[key].values())
        design = _plan(topology, native.plan, spec, units, native.program)
        for i in spec.rows:
            plans[i].append(replace(design, total_reserved_bandwidth=totals[key, i]))
    return plans


def _attributed(topology, sets, setup, allocations, count, wanted):
    """The LSPs of the `wanted` rows, each with its part of the traffic and the plan."""
    per_row = [[] for _ in range(count)]
    pending = [{} for _ in range(count)]
    next_entry = [0] * count
    graph = topology.graph
    graph_targets = graph.edge_destinations()
    for key, spec in sets.items():
        if wanted.isdisjoint(spec.rows):
            continue
        native = setup[key]
        original = _program(topology, native.program)
        amounts = [allocations[key].get(i, 0) for i in spec.rows]
        chosen = [(j, i) for j, i in enumerate(spec.rows) if i in wanted]
        remaining = list(amounts)
        entry_groups = [[] for _ in amounts]
        entry_id = max(next_entry[i] for i in spec.rows)
        paths = native.program.tunnels
        # A reserving LSP without a path keeps its share, which waits at the head.
        takes_part = [spec.reserving or path.edges is not None for path in paths]
        shares_by_row, first = [], 0
        for amount in amounts:
            shares_by_row.append(iter(lsp_units(first, amount, sum(takes_part))))
            first += amount
        for path, tunnel, takes in zip(
            paths, original.tunnels, takes_part, strict=True
        ):
            edges = path.edges or ()
            route = ngc.Path(graph, tuple((edge,) for edge in edges)) if edges else None
            source = (
                int(graph_targets[edges[0]])
                if edges and path.head >= len(topology.node_names)
                else path.head
            )
            requested = _claims(path.requested_bandwidth, amounts)
            reserved = _claims(path.reserved_bandwidth, amounts)
            planned = _claims(path.planned_bandwidth, amounts)
            for j, i in chosen:
                units = next(shares_by_row[j]) if takes else 0
                remaining[j] -= units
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
        for j, i in chosen:
            next_entry[i] = entry_id
            if remaining[j]:
                pending[i][spec.head] = pending[i].get(spec.head, 0) + remaining[j]
            per_row[i].append(tuple(entry_groups[j]))
    return per_row, pending


def _merge_plans(plans):
    """One plan for all the LSP sets that a row uses."""

    def total(name):
        values = tuple(getattr(plan, name) for plan in plans)
        return None if None in values else sum(values)

    if len(plans) < 2:
        return plans[0] if plans else None
    return TunnelPlan(
        design_demand=sum(plan.design_demand for plan in plans),
        pairs=tuple(pair for plan in plans for pair in plan.pairs),
        total_reserved_bandwidth=sum(plan.total_reserved_bandwidth for plan in plans),
        total_planned_bandwidth=total("total_planned_bandwidth"),
        total_tunnel_cost=total("total_tunnel_cost"),
        headroom_penalty=total("headroom_penalty"),
        max_lossless_offer=total("max_lossless_offer"),
    )


def set_demands(parts, specs, plans):
    """What the rows ask of each LSP set. A row with a choice asks its amount once.

    It goes to the heads that reach a tail. A controller has divided it among the tails.
    Head ends try to reserve all of it to every tail: what they hold counts, and the rest
    is asked of the first tail.
    """
    room = {rank: sum(h.bandwidth for h in p.by_head) for rank, p in plans.items()}
    asked = dict.fromkeys(plans, 0)
    requests = []
    for ask, groups in parts:
        live = [g for g in groups if any(plans[rank].by_head for rank in g)] or groups
        requests += zip(live, split_units(ask, len(live)), strict=True)
    for group, rest in sorted(requests, key=lambda request: len(request[0])):
        for rank in group if len(group) > 1 else ():
            units = min(rest, max(0, room[rank] - asked[rank]))
            asked[rank] += units
            rest -= units
        first = next((rank for rank in group if plans[rank].by_head), group[0])
        asked[first] += rest
    for rank, plan in plans.items():
        if plan.by_head and not specs[rank].reserving:
            asked[rank] = int(plan.design_demand)
    return asked


def controlled_plan(topology, row, specs, asked, captured, bindings, mesh):
    """The plan of the LSP sets that one claim of a controlled priority uses."""

    def set_plan(rank):
        native = captured.lsp_plans[rank]
        return _plan(topology, native, specs[rank], asked[rank], None)

    ranks = {rank for ranks in bindings.values() for rank in ranks}
    plan = _merge_plans([set_plan(rank) for rank in sorted(ranks)])
    if plan is None:
        return None
    cost = plan.total_tunnel_cost
    if cost is not None and row.program is not None:
        cost -= synthetic_cost(topology, row.program)
    return replace(
        plan,
        total_tunnel_cost=cost,
        total_reserved_bandwidth=(
            sum(int(flow.assigned) for flow in row.by_tunnel)
            if isinstance(mesh.routing, DistributedTE)
            else 0
        ),
    )


def planned_loads(graph, programs):
    """What controllers planned on every link for the LSPs of these sets."""
    loads = np.zeros(graph.num_edges(), dtype=np.int64)
    for program in programs:
        for lsp in program.tunnels:
            for edge in lsp.edges or ():
                loads[edge] += lsp.planned_bandwidth
    return loads


def _share_by_cost(units, offers):
    """Divide units among tails that each offer steps of (cost, room).

    The cheapest steps fill first. Tails at one cost get equal shares up to their room,
    and the first of them the units that are left over.
    """
    shares = dict.fromkeys(offers, 0)
    for cost in sorted({cost for steps in offers.values() for cost, _ in steps}):
        room = {
            tail: free
            for tail, steps in offers.items()
            if (free := sum(size for price, size in steps if price == cost)) > 0
        }
        while units and room:
            for tail, share in zip(
                tuple(room), split_units(units, len(room)), strict=True
            ):
                taken = min(share, room[tail])
                shares[tail] += taken
                units -= taken
                room[tail] -= taken
                if not room[tail]:
                    del room[tail]
    return shares


def _allocations(
    topology, sets, choices, asks, set_masks, capacities, marks, marked_nodes
):
    """Divide what is asked among the LSP sets, as units by set and row.

    A row with a choice of tails sends its units where the paths cost least. Tails at one
    cost share them equally, and capacity only bounds what a tail gets.
    `capacities` are those for traffic, for reservations and for the plans of controllers.
    """
    graph = topology.graph
    available, unreserved, plannable = capacities
    # A controller plans on what the plans of older priorities leave.
    planning = {
        True: ((available, unreserved), np.minimum(available, unreserved)),
        False: ((plannable, plannable), plannable),
    }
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
            (service, reservable), _ = planning[sets[key].reserving]
            entry = ngc.FlowLedger(graph, service, reservation_baseline=reservable)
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
                    planning[spec.reserving][1],
                    (spec.head,),
                    {spec.tail},
                ),
            )
            # Find the largest design that the clear set carries whole.
            low = 0
            while low < high:
                amount = (low + high + 1) // 2
                if probe(key, amount, clear=True)[0] == amount:
                    low = amount
                else:
                    high = amount - 1
            clear_caps[key] = low
        return clear_caps[key]

    limits = (
        {}
        if any(len(group) > 1 for value in choices.values() for group in value)
        else None
    )

    allocations = {key: {} for key in sets}
    # The cost and the size of each path to a tail, for as much as it can take.
    paths = {}
    if limits is not None:
        # Combined destinations remain one claim, divided among their tails.
        entries = {
            kind: ngc.FlowLedger(graph, service, reservation_baseline=reservable)
            for kind, ((service, reservable), _) in planning.items()
        }
        for key, spec in sets.items():
            routing = spec.config.routing
            limit = routing.tunnel_count.per_head * _widest(
                graph,
                set_masks[key],
                planning[spec.reserving][1],
                (spec.head,),
                {spec.tail},
            )
            if limit:
                owner = ngc.FlowPolicy(
                    entries[spec.reserving],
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
                result = owner.evaluate(float("inf"), outputs=_SETUP)
                owner.remove()
                limit = min(limit, result.delivered)
                paths[key] = [
                    (tunnel.path_cost, traffic.delivered)
                    for tunnel, traffic in zip(
                        result.program.tunnels, result.by_tunnel, strict=True
                    )
                ]
            limits[key] = limit
    free = None if limits is None else limits.copy()

    def steps(key):
        """Return the cost and size of the paths that earlier rows leave to a tail."""
        booked, left = limits[key] - free[key], max(0, free[key])
        for cost, size in sorted(paths.get(key, ())):
            skipped = min(size, booked)
            booked -= skipped
            taken = min(size - skipped, left)
            left -= taken
            if taken:
                yield cost, taken

    requests = [
        (i, group, units)
        for i, asked in enumerate(asks)
        if i in choices
        for group, units in zip(
            choices[i], split_units(asked, len(choices[i])), strict=True
        )
    ]
    for i, group, rest in sorted(requests, key=lambda row: len(row[1])):
        if len(group) == 1:
            allocations[group[0]][i] = rest
            if free is not None:
                free[group[0]] -= rest
            continue
        assert free is not None and limits is not None
        granted = dict.fromkeys(group, 0)

        def grant(shares, granted=granted):
            for key, units in shares.items():
                granted[key] += units
                free[key] -= units

        offers = {key: tuple(steps(key)) for key in group}
        if marks is not None or any(key[2] in marked_tails for key in group):
            samples = [probe(key, min(rest, max(0, free[key]))) for key in group]
            if any(crossings for _, crossings, _ in samples):
                clear_offers = {key: () for key in group}
                for key in group:
                    booked = limits[key] - free[key]
                    units = min(rest, max(0, clear_capacity(key) - booked))
                    if units:
                        _, _, cost = probe(key, units, clear=True)
                        clear_offers[key] = ((Fraction(cost, units), units),)
                grant(_share_by_cost(rest, clear_offers))
                rest -= sum(granted.values())

                def spill_score(key, granted=granted, rest=rest):
                    clear_units = granted[key]
                    clear_cost = probe(key, clear_units, clear=True)[2]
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

                offers = {
                    key: ((spill_score(key), max(0, free[key])),) for key in group
                }
        shares = _share_by_cost(rest, offers)
        grant(shares)
        rest -= sum(shares.values())
        if rest:
            # Every tail is full. What fits nowhere is lost on the way to all of them.
            full = [key for key in group if limits[key]] or group
            grant(dict(zip(full, split_units(rest, len(full)), strict=True)))
        for key, units in granted.items():
            allocations[key][i] = units
    return allocations


def place(
    topology,
    rows,
    demands,
    entries,
    asks,
    mask,
    available,
    unreserved,
    plannable,
    opts,
    outputs,
    as_replay,
    remove_policies,
    *,
    keep_holds,
    described,
    marks=None,
    marked_nodes=(),
    laid: Mapping[tuple, ngc.ForwardingProgram] = MappingProxyType({}),
    paths_only=False,
):
    """Install the uncontrolled offers of one priority.

    `described` says that some output reads the rows by source or by LSP. Without it, only
    rows that cross an overfull link get a `MeshInstall` and go through the loss rule, and
    the others get a `WholeDelivery`. If ordinary rows share the priority, their traffic is
    known only from the loss rule, and every row goes through it.
    The second result has the installations of the rows, None for those without one.
    `laid` has the LSPs of the sets that are laid already.
    `paths_only` is for a caller that needs no more than the LSPs. The rows are then
    all of meshes, and they count as delivered: sharing a full link may not settle.
    """
    graph = topology.graph
    count = len(rows)
    sets, choices = _sets(topology, rows, demands, marks)
    restrictions = tuple(demand._restrictions for demand in demands)
    set_masks = _set_masks(topology, mask, sets, restrictions)
    ordinary = [i for i in range(count) if i not in choices]
    plans_around_mesh = bool(ordinary) and any(
        not spec.reserving for spec in sets.values()
    )
    allocations = _allocations(
        topology,
        sets,
        choices,
        asks,
        set_masks,
        (available, unreserved, plannable),
        marks,
        marked_nodes,
    )
    ledger = ngc.FlowLedger(graph, available, reservation_baseline=unreserved)
    owners = []
    try:
        new = {key: spec for key, spec in sets.items() if key not in laid}
        before = np.maximum(plannable - planned_loads(graph, laid.values()), 0)
        planned, left = _lay(topology, new, allocations, set_masks, available, before)
        setup = {
            **planned,
            **{key: _Placed(laid[key]) for key in sets if key in laid},
        }
        for key, spec in sets.items():
            amount = sum(allocations[key].values())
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
            if spec.reserving:
                owner, setup[key] = _native_setup(
                    spec, ledger, set_masks[key], amount, True
                )
                owners.append(owner)
        parts = _parts(sets, setup, allocations, count)
        if described or ordinary:
            loads, sharing = [0] * graph.num_edges(), set(choices)
        else:
            loads, sharing = _overfull(parts, available)
            for i in sharing:
                _add_loads(loads, parts[i], -1)
        fragments, pending = _attributed(
            topology, sets, setup, allocations, count, sharing
        )
        installs: list[MeshInstall | ngc.ForwardingReplay | None] = [None] * count
        for i in sorted(sharing):
            keys = [key for group in choices[i] for key in group]
            installs[i] = MeshInstall(
                rows[i].forwarding.name,
                ("demands", rows[i].demand, *rows[i].branch, "destinations"),
                Program._create(
                    tuple(
                        dict.fromkeys(
                            _node(topology, setup[key].program.sources[0])
                            for key in keys
                        )
                    ),
                    rows[i].flow.destinations,
                    None,
                    tuple(entry.tunnel for group in fragments[i] for entry in group),
                ),
                tuple(dict.fromkeys(sets[key].head for key in keys)),
                tuple(
                    sorted(
                        topology.node_id_by_name[node]
                        for node in demands[i].endpoints.sources
                    )
                ),
                tuple(fragments[i]),
                tuple(pending[i].items()),
                asks[i],
            )
        ordinary_ledger = ledger
        if plans_around_mesh:
            # Account for the mesh traffic without turning distributed plans into reservations.
            # The final lossy delivery still shares links across all rows.
            around = available.copy()
            for reading in deliver(
                topology,
                tuple(row for row in installs if row is not None),
                mask,
                available,
                range(graph.num_nodes()),
                (),
            ):
                for edge, units in reading.edge_flows:
                    around[edge] -= units
            ordinary_ledger = ngc.FlowLedger(
                graph, around, reservation_baseline=ledger.unreserved()
            )
        normal = {}
        for i in ordinary:
            config, eligible, _ = entries[i]
            sources, targets = demands[i]._native_endpoints
            owner = ngc.FlowPolicy(
                ordinary_ledger,
                sources,
                targets,
                config,
                topology._routing_mask(eligible, *restrictions[i]),
            )
            owners.append(owner)
            normal[i] = owner.evaluate(asks[i], outputs=opts)
            installs[i] = as_replay(i, normal[i], asks[i])
        results: list = [WholeDelivery(asks[i], parts[i]) for i in range(count)]
        if paths_only:
            results = [MeshDelivery(ask, 0, (), (), (), ()) for ask in asks]
        else:
            shared = [i for i in range(count) if installs[i] is not None]
            for i, result in zip(
                shared,
                deliver(
                    topology,
                    tuple(installs[i] for i in shared),
                    mask,
                    available,
                    range(graph.num_nodes()),
                    (),
                )
                if shared
                else (),
                strict=True,
            ):
                results[i] = result
                for edge, units in result.edge_flows:
                    loads[edge] += units
        reserved = ledger.reserved() if keep_holds else None
    finally:
        remove_policies(owners)

    holds, plans = [None] * count, [[] for _ in range(count)]
    if outputs.edge_reservations or outputs.plan:
        holds, totals = _reservations(topology, sets, setup, allocations, count)
        if outputs.plan:
            plans = _set_plans(topology, sets, setup, allocations, totals, count)
    # `left` lacks the plans of the rows that a controller planned, now or before.
    by_controller = {
        i for spec in sets.values() if not spec.reserving for i in spec.rows
    }
    for i, result in enumerate(results):
        if i not in by_controller:
            for edge, units in result.edge_flows:
                left[edge] -= units
    carried = np.array(loads, dtype=np.int64)
    snapshot = available - carried
    draws = []
    for i, (install, result) in enumerate(zip(installs, results, strict=True)):
        draws.append(
            _Draw(
                asks[i],
                asks[i],
                int(Termination.COMPLETE),
                normal.get(i),
                result,
                0 if i in choices else unassigned_units(install, asks[i]),
                demands[i],
                snapshot=snapshot,
                mesh_plan=_merge_plans(plans[i]),
                mesh_reservations=holds[i],
                mesh_program=install.program
                if isinstance(install, MeshInstall) and i in choices
                else None,
            )
        )
    return draws, tuple(installs), carried, reserved, np.maximum(left, 0)
