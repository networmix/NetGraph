"""Settled BGP for one domain. All graph keys here are Model row numbers."""

from collections import Counter, defaultdict
from fractions import Fraction
from functools import lru_cache, partial
from heapq import heappop, heappush

from netlab_model import ForwardingFailure
from netlab_sim.bgp import (
    Path,
    announce,
    ordered_hops,
    select,
    tunnel_pairs,
)

from ngraph.analysis.meshes import MeshDelivery, _Reading, _Source
from ngraph.analysis.placement_values import _Draw, _Evaluation
from ngraph.analysis.states import not_settled
from ngraph.analysis.topology import _ColumnInput
from ngraph.analysis.units import UnitsSettings
from ngraph.frontend._bgp_history import Part, parts_with_a_way_back
from ngraph.frontend._bgp_sharing import Row, Sharing, SharingDidNotSettle
from ngraph.frontend._controller import _ControllerFailure, _paths, _programs
from ngraph.frontend._placement_cases import ControllerBatch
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
    """Settle BGP for one destination.

    Return the peers and links, or exits and -1, that each router chooses, and all routes
    that it has heard by the same keys.

    This function reads its arguments and nothing else. `rules` holds the AS numbers, the
    AS number of a drain, whether multipath is on, the routers that announce only routes
    with an empty AS path to other ASes, and how many times each router accepts its own AS
    number in a path. `external` has the peers and links
    of each router towards other ASes, and `listeners` the routers of its own AS that hear
    it. `price((speaker, listener))` is asked only for the cost to several speakers that a
    router compares. `extra` and `port` prepend AS numbers by router and by link.
    """
    asn, drain_asn, multipath, own_only, allowas_in = rules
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
                    else announce(
                        path, asn[node], drain_asn, added, None, node in own_only
                    ),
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
                allowas_in[node],
            )
            choices[node] = tuple(key for key, _ in winners)
            winner = winners[0][1] if winners else None
            if best.get(node) != winner:
                if winner is None:
                    del best[node]
                else:
                    best[node] = winner
                changed.add(node)
    return choices, learned


class _Routes:
    """One live graph with a lazily settled table for each destination.

    In a branch (peer, wire, weight), -1 denotes a recursive BGP next hop.
    Component tables use local ranks so equal parts can reuse the same result
    even when their routers and parallel links have different global rows.
    """

    def __init__(self, owner, case, capacities, state=None):
        plan = owner.plan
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
            if not (ca and cb):
                continue
            ab = case.metrics.get(owner.direction[i, a], ab)
            ba = case.metrics.get(owner.direction[i, b], ba)
            if open_r:
                ab = ba = max(ab, ba)
            inner[wire] = (a, b, ab, ba, ca, cb)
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

    def _announced(self, target, price):
        plan = self.plan
        rules = (
            plan.asn,
            plan.drain_asn,
            self.multipath,
            plan.own_only,
            plan.allowas_in,
        )
        return settle(
            target, rules, self.external, self.internal, price, self.extra, self.port
        )

    def _price(self, pair):
        speaker, listener = pair
        return self.internal[speaker][listener]

    def _settle(self, target):
        """The choices for a target, kept for other IGP costs if they were made without a price."""
        if target in self.reusable:
            return self.reusable[target]
        priced = False

        def price(pair):
            nonlocal priced
            priced = True
            return self._price(pair)

        choices, _ = self._announced(target, price)
        if not priced:
            self.reusable[target] = choices
        return choices

    def heard(self, target):
        """The routes to a target that each router gets from its peers, also those it refuses."""
        return self._announced(target, self._price)[1]

    def _inside(self, node, target):
        """Whether the IGP has a path from a router to a target."""
        if node not in self.parts or target not in self.parts[node][1]:
            return False
        return self.parts[node][1][target] in self.tables[node][0]

    def branches(self, node, target, mesh):
        if target not in self.routes:
            self.routes[target] = (
                self._settle(target) if target not in self.down else {}
            )
        exits = self.routes[target].get(node, ())
        if not mesh and not (exits and exits[0][1] >= 0) and self._inside(node, target):
            # The IGP has the addresses of the routers of its AS, also where no session
            # of iBGP stands. A router prefers it to iBGP, but not to a route over eBGP.
            exits = ((target, -1),)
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
            raise self._loops(
                branches.keys() - {node for node, _ in order}, target, mesh
            )
        return order

    def _loops(self, left, target, mesh):
        """Name the routers of a loop. `left` has them and the routers behind them."""
        before = {
            peer: node
            for node in sorted(left)
            for peer, _, _ in self.branches(node, target, mesh)
            if node != target and peer in left
        }
        node, met = min(before), []
        while node not in met:
            met.append(node)
            node = before[node]
        nodes = self.owner.request.model.nodes
        loop = ", ".join(nodes.address(sorted(met[met.index(node) :])))
        return _Unsettled(
            f"the routers {loop} send traffic for {nodes.addresses[target]} round in a "
            "loop. Routers of one AS can do that if their `allowas_in` differs, as they "
            "then choose different exits. Give them the same, or ask a "
            "`loss_over_time` question for the loss"
        )

    def far_end(self, link, node):
        return self.end[link, node]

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


class Wiring:
    """The routers and links that BGP runs on, whatever a question asks of them."""

    def __init__(self, request):
        self.announcements = None, {}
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
        self.igp = lru_cache(256)(_igp)
        self.part = lru_cache(64)(partial(Part, self.igp))


class Bgp(Wiring):
    """One question's immutable inputs and local component caches."""

    def __init__(self, request, roster):
        super().__init__(request)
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
        self.pairs = tunnel_pairs(self.plan.part, external, ends)
        self.priorities = [leaf.priority for leaf in roster.leaves]
        self.youngest = max((p for _, p in meshes.values()), default=0)
        domain = request.model.domains.addresses[self.plan.domain]
        self.controller = ControllerBatch(
            domain, meshes, reference=_controller, inputs=_inputs
        )

    def evaluate(self, work, roster, topology, job, mask, outputs) -> _Evaluation:
        case = job.record.pattern
        state = self.request.states[case.state] if isinstance(case, BgpCase) else None
        routes = _Routes(self, case, _capacity_grid(work.prepared, case), state)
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

    def _depends_on_history(self, rows, indices, parts):
        """Say which LSPs can change what comes to them."""
        meshes = sorted({rows[i].mesh for i in indices if rows[i].mesh is not None})
        plan, nodes = self.plan, self.request.model.nodes.addresses
        # A number that several parts share does not tell which one is meant.
        intact = Counter(plan.asn[first] for first in set(plan.part.values()))
        here = Counter(plan.asn[node] for node in parts)
        systems = [
            f"{asn} at {nodes[node]}" if max(intact[asn], here[asn]) > 1 else str(asn)
            for asn, node in sorted((plan.asn[node], node) for node in parts)
        ]
        return _Unsettled(
            "the outcome can depend on what happened before: what the LSPs of "
            f"{', '.join(meshes)} lose in AS {', '.join(systems)} can come back through "
            "other routers and change what these LSPs have to carry. Ask a "
            "`loss_over_time` question about one order of events"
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

    def _settle(self, routes, rows, work, topology):
        installed = {}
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
        return residual, results, snapshots

    def _run(self, work, roster, topology, routes, mask, outputs):
        rows = self._inputs(work, roster, routes)
        if back := parts_with_a_way_back(routes, rows, work.groups):
            raise self._depends_on_history(rows, *back)
        residual, results, snapshots = self._settle(
            routes, rows, work, topology if outputs.residual else None
        )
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
