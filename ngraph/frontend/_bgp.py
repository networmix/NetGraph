"""Settled BGP for one domain. All graph keys here are Model row numbers."""

from collections import defaultdict
from fractions import Fraction
from functools import lru_cache
from heapq import heappop, heappush

from netlab_model import ForwardingFailure
from netlab_sim.bgp import (
    Path,
    announce,
    ordered_hops,
    select,
    tunnel_pairs,
)

from ngraph.analysis.cases import Case
from ngraph.analysis.meshes import MeshDelivery, _Reading, _Source
from ngraph.analysis.placement_values import _Draw, _Evaluation
from ngraph.analysis.states import not_settled
from ngraph.analysis.topology import _ColumnInput
from ngraph.analysis.units import UnitsSettings
from ngraph.frontend._bgp_sharing import Row, Sharing, SharingDidNotSettle
from ngraph.frontend._controller import _ControllerFailure, _paths, _programs
from ngraph.frontend._lsp_cases import ControllerBatch
from ngraph.frontend._placement_reader import BgpCase, _capacity_grid
from ngraph.model._typed_network import DirectedLink, Network, RoutingDomain
from ngraph.model.demand import Demand, Flow, Mesh
from ngraph.results import Termination


class _Unsettled(Exception):
    pass


def _igp(size, links):
    """Distances and equal-cost first hops within one component."""
    graph = [[] for _ in range(size)]
    for i, (a, b, ab, ba, *_caps) in enumerate(links):
        if ab:
            graph[a].append((b, i, ab))
        if ba:
            graph[b].append((a, i, ba))
    tables = []
    for source in range(size):
        costs = {source: 0}
        hops = {source: set()}
        queue = [(0, source)]
        while queue:
            cost, node = heappop(queue)
            if costs[node] != cost:
                continue
            for peer, link, metric in graph[node]:
                total = cost + metric
                first = {(peer, link)} if node == source else hops[node]
                if peer not in costs or total < costs[peer]:
                    costs[peer] = total
                    hops[peer] = first.copy()
                    heappush(queue, (total, peer))
                elif costs[peer] == total:
                    hops[peer].update(first)
        tables.append((costs, hops))
    return tables


def settle(target, rules, external, listeners, price, extra, port):
    """Settle BGP for one destination: the peers and links, or exits and -1, that each router chooses.

    This function reads its arguments and nothing else. `rules` holds the AS numbers, the
    AS number of a drain and whether multipath is on. `external` has the peers and links
    of each router towards other ASes, and `listeners` the routers of its own AS that hear
    it. `price((speaker, listener))` is asked only for the cost to several speakers that a
    router compares. `extra` and `port` prepend AS numbers by router and by link.
    """
    asn, drain_asn, multipath = rules
    choices = {}
    learned = defaultdict(dict)
    best = {target: Path()}
    changed = {target}
    seen = set()
    advertised = set()
    while changed:
        signature = (frozenset(best.items()), frozenset(changed))
        if signature in seen:
            raise _Unsettled("BGP announcements repeat without settling")
        seen.add(signature)
        dirty = set()
        for node in sorted(changed):
            path = best.get(node)
            more = extra.get(node, 0)

            def send(peer, wire, update, node=node, dirty=dirty):
                if peer == target:
                    return
                table = learned[peer]
                key = (node, wire)
                if table.get(key) == update:
                    return
                if update is None:
                    del table[key]
                else:
                    table[key] = update
                dirty.add(peer)

            for peer, wire in external.get(node, ()):
                added = more + port.get((wire, node), 0)
                send(
                    peer,
                    wire,
                    None
                    if path is None
                    else announce(path, asn[node], drain_asn, added, None),
                )
            internal = (
                None
                if path is None
                else announce(path, asn[node], drain_asn, more, node)
            )
            if internal is None:
                if node not in advertised:
                    continue
                advertised.remove(node)
            else:
                advertised.add(node)
            for peer in listeners.get(node, ()):
                send(peer, -1, internal)
        changed = set()
        for node in sorted(dirty):
            routes = sorted(learned[node].items())
            compared = sum(wire < 0 for (_, wire), _ in routes) > 1
            winners = select(
                (
                    (key, path, price((key[0], node)) if compared and key[1] < 0 else 0)
                    for key, path in routes
                ),
                asn[node],
                drain_asn,
                multipath,
            )
            choices[node] = tuple(key for key, _ in winners)
            winner = winners[0][1] if winners else None
            if best.get(node) != winner:
                if winner is None:
                    del best[node]
                else:
                    best[node] = winner
                changed.add(node)
    return choices


class _Routes:
    """One live graph with a lazily settled table for each destination.

    In a branch (peer, wire, weight), -1 denotes a recursive BGP next hop.
    Component tables use local ranks so equal parts can reuse the same result
    even when their routers and parallel links have different global rows.
    """

    def __init__(self, owner, case, capacities):
        self.healthy = case == Case()
        plan = owner.plan
        state = owner.request.states[case.state] if isinstance(case, BgpCase) else None
        self.extra = {} if state is None else dict(state.as_path_prepend)
        self.port = (
            {}
            if state is None
            else {(link, n): k for link, n, k in state.link_as_path_prepend}
        )
        self.prefix = (
            {}
            if state is None or plan.forwarding.options.get("igp") == "open_r"
            else dict(state.prefix_metric)
        )
        self.plan = plan
        self.external = defaultdict(list)
        self.down = {owner.nodes[i] for i in case.nodes}
        self.blocked = set()
        if isinstance(case, BgpCase):
            self.blocked = {
                (owner.links[e.link], owner.nodes[e.from_]) for e in case.drops
            }
        self.end = {}
        self.capacity = {}
        self.parts = {}
        self.routes = {}
        self.tables = {}
        self.internal = {}
        self.multipath = plan.forwarding.options["multipath"]
        open_r = plan.forwarding.options.get("igp") == "open_r"
        adjacent = defaultdict(set)
        inner = {}
        for i, (wire, a, b, ab, ba) in enumerate(owner.wires):
            ca, cb = map(int, capacities[i])
            self.end[wire, a], self.end[wire, b] = b, a
            self.capacity[wire, a], self.capacity[wire, b] = ca, cb
            if plan.asn[a] != plan.asn[b]:
                if ca and cb:
                    self.external[a].append((b, wire))
                    self.external[b].append((a, wire))
                continue
            if not (ca or cb) or open_r and not (ca and cb):
                continue
            ab = case.metrics.get(owner.direction[i, a], ab)
            ba = case.metrics.get(owner.direction[i, b], ba)
            if open_r:
                ab = ba = max(ab, ba)
            inner[wire] = (a, b, ab if ca else 0, ba if cb else 0, ca, cb)
            adjacent[a].add(wire)
            adjacent[b].add(wire)
        remaining = set(adjacent)
        while remaining:
            todo = [remaining.pop()]
            nodes = set(todo)
            links = set()
            while todo:
                node = todo.pop()
                for link in adjacent[node]:
                    links.add(link)
                    peer = self.end[link, node]
                    if peer in remaining:
                        remaining.remove(peer)
                        nodes.add(peer)
                        todo.append(peer)
            members = tuple(sorted(nodes))
            ids = {n: i for i, n in enumerate(members)}
            wires = tuple(sorted(links))
            layout = tuple(
                (ids[a], ids[b], *rest)
                for a, b, *rest in (inner[link] for link in wires)
            )
            tables = owner.igp(len(nodes), layout)
            for i, n in enumerate(members):
                self.parts[n] = (members, ids, wires, layout)
                self.tables[n] = tables[i]
                self.internal[n] = {
                    members[j]: tables[j][0][i] + self.prefix.get(n, 0)
                    for j in tables[i][0]
                    if j != i and i in tables[j][0]
                }
        # Cache only the most recent session graph. A table is reusable
        # across IGP cost changes only when it was made without asking for a
        # price. Physical hops always use today's IGP.
        sessions = (
            {n: tuple(peers) for n, peers in self.external.items()},
            {n: frozenset(peers) for n, peers in self.internal.items()},
            self.extra,
            self.port,
        )
        previous, tables_by_target = owner.announcements
        if sessions != previous:
            tables_by_target = {}
            owner.announcements = sessions, tables_by_target
        self.reusable = tables_by_target
        self.owner = owner

    def _settle(self, target):
        """The choices for a target, kept for other IGP costs if they were made without a price."""
        if target in self.reusable:
            return self.reusable[target]
        priced = False

        def price(pair):
            nonlocal priced
            priced = True
            speaker, listener = pair
            return self.internal[speaker][listener]

        plan = self.plan
        choices = settle(
            target,
            (plan.asn, plan.drain_asn, self.multipath),
            self.external,
            self.internal,
            price,
            self.extra,
            self.port,
        )
        if not priced:
            self.reusable[target] = choices
        return choices

    def branches(self, node, target, mesh):
        if target not in self.routes:
            self.routes[target] = (
                self._settle(target) if target not in self.down else {}
            )
        exits = self.routes[target].get(node, ())
        if not exits:
            return ()
        if exits[0][1] >= 0 or mesh:
            return tuple(ordered_hops((peer, wire, 1) for peer, wire in exits))
        # A recursive IP route merges equal physical adjacencies before rounding.
        members, ids, wires, _ = self.parts[node]
        if len(exits) == 1:
            hops = self.tables[node][1][ids[exits[0][0]]]
            return tuple(ordered_hops((members[i], wires[w], 1) for i, w in hops))
        weights = defaultdict(Fraction)
        for peer, _ in exits:
            hops = self.tables[node][1][ids[peer]]
            for hop, wire in hops:
                weights[members[hop], wires[wire]] += Fraction(1, len(hops))
        return tuple(ordered_hops((*key, w) for key, w in weights.items()))

    def walk_order(self, source, target, mesh):
        """Collect all inputs to a router before rounding its next split."""
        pending = [source]
        branches = {}
        degree = defaultdict(int)
        while pending:
            node = pending.pop()
            if node in branches:
                continue
            steps = self.branches(node, target, mesh) if node != target else ()
            branches[node] = steps
            for peer, _, _ in steps:
                degree[peer] += 1
                pending.append(peer)
        pending = [n for n in branches if not degree[n]]
        order = []
        while pending:
            node = pending.pop()
            order.append((node, branches[node]))
            for peer, _, _ in branches[node]:
                degree[peer] -= 1
                if not degree[peer]:
                    pending.append(peer)
        if len(order) != len(branches):
            raise _Unsettled("settled BGP forwarding contains a loop")
        return order

    def far_end(self, link, node):
        return self.end[link, node]

    def surviving(self, installed):
        """Keep the LSPs of the old installation that are whole."""

        def live(head, path):
            for wire in path:
                if not self.capacity[wire, head]:
                    return False
                head = self.end[wire, head]
            return True

        return {
            key: tuple(path for path in group if live(key[1], path))
            for key, group in installed.items()
        }

    def place(self, offers, loads):
        """The paths of the LSPs for each offer, in the order of their numbers.

        `loads` has the units beside the meshes on each direction, by priority.
        """
        parts = defaultdict(list)
        for (mesh, head, tail), amount in offers.items():
            if head in self.parts and tail in self.parts[head][1]:
                parts[self.parts[head][0]].append((mesh, head, tail, amount))
        installed = {}
        requests = []
        for members, rows in parts.items():
            _, ids, wires, layout = self.parts[members[0]]
            local = tuple((m, ids[h], ids[t], amount) for m, h, t, amount in rows)
            beside = tuple(
                ((i, end), loads[wire, members[end]])
                for i, wire in enumerate(wires)
                for end in layout[i][:2]
                if (wire, members[end]) in loads
            )
            requests.append((len(members), layout, local, beside))
        for (members, rows), groups in zip(
            parts.items(), self.owner.controller.place(requests), strict=True
        ):
            wires = self.parts[members[0]][2]
            for (mesh, h, t, _), paths in zip(rows, groups, strict=True):
                installed[mesh, h, t] = tuple(
                    tuple(wires[i] for i in path) for path in paths
                )
        return installed


def _inputs(domain, meshes, size, links, offers, loads):
    """Lay the LSPs of all priorities in local router and link order."""
    names = tuple(f"r{i:08d}" for i in range(size))
    network = Network(
        names,
        [link[0] for link in links],
        [link[1] for link in links],
        [(link[4], link[5]) for link in links],
        [(link[2] or 1, link[3] or 1) for link in links],
        routing_domains=(RoutingDomain(tuple(range(size))),),
    )
    columns = _ColumnInput(network, routing_domain_labels=(domain,))
    demands = []
    for mesh, head, tail, units in offers:
        policy, priority = meshes[mesh]
        demands.append(
            Demand(
                f"{mesh}[{names[head]}->{names[tail]}]",
                units,
                Flow((head,), (tail,)),
                policy,
                priority,
            )
        )
    return (
        columns,
        UnitsSettings(resolution=1),
        demands,
        tuple(i for i, link in enumerate(links) if not link[4] or not link[5]),
        {DirectedLink(*edge): rows for edge, rows in loads},
    )


def _controller(domain, meshes, size, links, offers, loads):
    programs = _programs(*_inputs(domain, meshes, size, links, offers, loads))
    return tuple(tuple(path for _, path in _paths(program)) for program in programs)


def _fixed_inputs(rows):
    """Can an installation change any subsequent controller reading?

    A sufficient test for independence is that each path uses at most one
    tunnel group and no external direction before a group also carries
    traffic after a group. Then even contention upstream is independent of
    the installation. Include all priorities. Mixed IP traffic can contend
    on the tunnel links themselves, so use both starts there.
    """
    before = set()
    after = set()
    for source, _, mesh, count, order in rows:
        if not count:
            continue
        if mesh is None:
            return False
        upstream = {source}
        downstream = set()
        for node, legs in order:
            for peer, wire, _ in legs:
                if wire < 0:
                    if node in downstream:
                        return False
                    downstream.add(peer)
                else:
                    if node in upstream:
                        before.add((node, wire))
                        upstream.add(peer)
                    if node in downstream:
                        after.add((node, wire))
                        downstream.add(peer)
    return before.isdisjoint(after)


def _tunnels_on_the_way(rows):
    """The tunnel groups that some traffic can enter, whatever is installed or lost.

    No other group ever gets an offer. It takes no capacity, so the controller
    need not lay it.
    """
    return {
        (mesh, node, peer)
        for _, _, mesh, count, order in rows
        if count
        for node, legs in order
        for peer, wire, _ in legs
        if wire < 0
    }


def _different_meshes(first, second):
    return ", ".join(
        sorted(
            {
                key[0]
                for key in first.keys() | second.keys()
                if first.get(key) != second.get(key)
            }
        )
    )


class Bgp:
    """One question's immutable inputs and local component caches."""

    def __init__(self, request, roster):
        self.announcements = None, {}
        self._healthy = None
        self.request = request
        self.plan = request.bgp
        cols = request.network
        self.nodes = cols.leaves.tolist()
        self.links = cols.link_rows.tolist()
        self.wires = tuple(
            zip(
                self.links,
                cols.a.tolist(),
                cols.b.tolist(),
                map(int, cols.metric.from_a.values()),
                map(int, cols.metric.from_b.values()),
                strict=True,
            )
        )
        positions = {node: i for i, node in enumerate(self.nodes)}
        self.direction = {
            (i, n): DirectedLink(i, positions[n])
            for i, (_, a, b, *_) in enumerate(self.wires)
            for n in (a, b)
        }
        meshes = {
            r.forwarding.name: (r.forwarding, r.priority)
            for r in roster.leaves
            if isinstance(r.forwarding, Mesh)
        }
        ends = {mesh: set() for mesh in meshes}
        for leaf in roster.leaves:
            if isinstance(leaf.forwarding, Mesh):
                ends[leaf.forwarding.name].update(
                    self.nodes[i] for i in (*leaf.flow.sources, *leaf.flow.destinations)
                )
        external = (
            (a, b) for _, a, b, *_ in self.wires if self.plan.asn[a] != self.plan.asn[b]
        )
        self.pairs = tunnel_pairs(self.plan.asn, external, ends)
        self.priorities = [leaf.priority for leaf in roster.leaves]
        self.youngest = max((p for _, p in meshes.values()), default=0)
        self.igp = lru_cache(256)(_igp)
        domain = request.model.domains.addresses[self.plan.domain]
        self.controller = ControllerBatch(
            domain, meshes, reference=_controller, inputs=_inputs
        )

    def evaluate(self, work, roster, topology, job, mask, outputs) -> _Evaluation:
        case = job.record.pattern
        routes = _Routes(self, case, _capacity_grid(work.prepared, case))
        try:
            return self._run(work, roster, topology, routes, mask, outputs)
        except (_Unsettled, _ControllerFailure) as error:
            return _Evaluation(
                topology,
                mask,
                topology.graph.edge_capacity_units(),
                (),
                failure=ForwardingFailure("loss_iteration", str(error)),
            )

    def _not_settled(self, error, priority):
        """Say which links of the model lose traffic for each other."""
        links, nodes = self.request.model.links, self.request.model.nodes
        ends = {wire: (a, b) for wire, a, b, *_ in self.wires}
        return _Unsettled(
            not_settled(
                priority,
                [
                    f"{links.addresses[wire]} ({', '.join(nodes.address(ends[wire]))}) "
                    f"from {nodes.addresses[node]}"
                    for wire, node in error.edges
                ],
                error.rounds,
            ).message
        )

    def _inputs(self, work, roster, routes):
        rows = []
        orders = {}
        for leaf, count in zip(roster.leaves, work.reference, strict=True):
            (src,), (dst,) = leaf.flow.sources, leaf.flow.destinations
            a, b = self.nodes[src], self.nodes[dst]
            mesh = leaf.forwarding.name if isinstance(leaf.forwarding, Mesh) else None
            if a in routes.down or b in routes.down:
                count = 0
            key = a, b, mesh is not None
            if count and key not in orders:
                orders[key] = routes.walk_order(a, b, mesh)
            rows.append(Row(a, b, mesh, count, orders.get(key, ())))
        return rows

    def _settle(self, routes, rows, work, installed, topology=None):
        previous = None
        seen = set()
        used = _tunnels_on_the_way(rows)
        while True:
            residual = routes.capacity.copy()
            offers: dict[tuple[str | None, int, int], int] = {
                pair: 0 for pair in self.pairs if pair in used
            }
            beside = defaultdict(dict)
            results = {}
            snapshots = {}
            for priority, indices in zip(work.priorities, work.groups, strict=True):
                sharing = Sharing(routes, rows, indices, installed, residual.copy())
                try:
                    flows = sharing.settle()
                except SharingDidNotSettle as error:
                    raise self._not_settled(error, priority) from error
                for i, flow in flows.items():
                    for edge, n in flow.passed.items():
                        residual[edge] -= n
                        if n and rows[i].mesh is None and priority < self.youngest:
                            row = beside[edge]
                            row[priority] = row.get(priority, 0) + n
                    for k, n in flow.entered.items():
                        offers[k] += n
                    results[i] = flow
                if topology is not None:
                    snapshot = self._residual(topology, residual)
                    snapshots.update(dict.fromkeys(indices, snapshot))
            loads = {edge: tuple(sorted(row.items())) for edge, row in beside.items()}
            if (offers, loads) == previous:
                break
            previous = offers, loads
            update = routes.place(offers, loads)
            if update == installed:
                break
            key = frozenset(update.items())
            if key in seen:
                meshes = _different_meshes(installed, update)
                raise _Unsettled(
                    f"BGP mesh placements repeat without settling in {meshes}"
                )
            seen.add(key)
            installed = update
        return installed, (offers, loads), residual, results, snapshots

    def _initial(self, work, roster, wanted):
        """The tunnels of the healthy network, with those `wanted` that carry nothing there."""
        # The healthy case need not be requested or evaluated first. Cache
        # only one traffic vector. Parallel evaluations may compute it twice.
        routes = _Routes(self, Case(), _capacity_grid(work.prepared, Case()))
        cached = self._healthy
        if cached is not None and cached[0] == work.reference:
            offers, loads = cached[1]
        else:
            rows = self._inputs(work, roster, routes)
            _, (offers, loads), *_ = self._settle(routes, rows, work, {})
            self._healthy = work.reference, (offers, loads)
        # The settled tunnels are those that the controller lays for the settled offers.
        return routes.place(
            {
                pair: offers.get(pair, 0)
                for pair in self.pairs
                if pair in offers or pair in wanted
            },
            loads,
        )

    def _run(self, work, roster, topology, routes, mask, outputs):
        rows = self._inputs(work, roster, routes)
        installed, reading, residual, results, snapshots = self._settle(
            routes,
            rows,
            work,
            {},
            topology if outputs.residual else None,
        )
        if routes.healthy:
            self._healthy = work.reference, reading
        elif self.pairs and not _fixed_inputs(rows):
            offers, _ = reading
            try:
                healthy = self._initial(work, roster, offers.keys())
                initial = routes.surviving(
                    {pair: healthy[pair] for pair in offers if pair in healthy}
                )
                if initial != installed:
                    warm, *_ = self._settle(routes, rows, work, initial)
                    changed = _different_meshes(installed, warm)
                    if changed:
                        raise _Unsettled(
                            f"BGP mesh {changed} depends on history. Empty and healthy "
                            "installations settled on different tunnels"
                        )
            except (_Unsettled, _ControllerFailure) as error:
                raise _Unsettled(
                    f"Starting from the healthy network: {error}"
                ) from error
        edges = self._edges(topology)
        native = {n: topology._native_nodes[i] for i, n in enumerate(self.nodes)}
        draws = []
        for i, (a, _, _, _, _) in enumerate(rows):
            offered = work.reference[i]
            delivered, sent, passed, _, tunnels = results[i]
            flows = tuple((edges[k], v) for k, v in passed.items() if v)
            drops = tuple(
                (edges[k], v)
                for k, entries in sent.items()
                if (v := sum(entries.values()) - passed.get(k, 0))
            )
            lost = sum(v for _, v in drops)
            missing = offered - delivered - lost
            delivery = MeshDelivery(
                delivered,
                missing,
                drops,
                flows,
                (_Source(native[a], offered, offered, delivered, missing, lost),),
                tuple(
                    _Reading(j, native[n], "up", v, d, v - d)
                    for j, (n, v, d) in enumerate(tunnels)
                ),
            )
            draws.append(
                _Draw(
                    offered,
                    offered,
                    Termination.NO_ROUTE
                    if offered and missing == offered
                    else Termination.COMPLETE,
                    None,
                    delivery,
                    0,
                    roster._demands[i],
                    snapshot=snapshots.get(i),
                )
            )
        return _Evaluation(
            topology,
            mask,
            self._residual(topology, residual),
            tuple(draws),
            delivery_capacities=self._residual(topology, routes.capacity),
        )

    def _edges(self, topology):
        return {
            (wire, node): int(topology.link_edges[i, j])
            for i, (wire, a, b, *_) in enumerate(self.wires)
            for j, node in enumerate((a, b))
        }

    def _residual(self, topology, residual):
        values = topology.graph.edge_capacity_units().copy()
        for edge, i in self._edges(topology).items():
            values[i] = residual[edge]
        return values
