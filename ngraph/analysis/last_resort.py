"""Case routing preferences on the graph used to compute forwarding."""

from collections import defaultdict
from fractions import Fraction
from heapq import heapify, heappop, heappush

import netgraph_core as ngc
import numpy as np

from ngraph.analysis.topology import _case_topology
from ngraph.analysis.units import LIMIT


def te_config(config, marks, *, support=None):
    """Pass the case's directed marks to the native TE admission and cost rules."""
    model = config.routing
    if isinstance(model, ngc.CentralizedTE):
        routing = ngc.CentralizedTE(
            source_allocation=model.source_allocation,
            source_weights=model.source_weights,
            support=model.support if support is None else support,
            tunnel_count=model.tunnel_count,
            prefer_headroom=model.prefer_headroom,
            last_resort=marks,
        )
    elif isinstance(model, ngc.DistributedTE):
        routing = ngc.DistributedTE(
            model.tunnel_count,
            cost_ceiling=model.cost_ceiling,
            min_unreserved_bandwidth=model.min_unreserved_bandwidth,
            tie_break=model.tie_break,
            parallel_edges=model.parallel_edges,
            last_resort=marks,
        )
    else:
        return config
    return ngc.FlowPolicyConfig(routing=routing, admission=config.admission)


def mark_mask(graph, allowed, marks):
    """Return an edge-only mask, omitting marks that cannot affect routing."""
    if not marks:
        return None
    indices = np.asarray(marks, dtype=np.int64)
    live = indices[allowed.edge_allowed()[indices]]
    return graph.eligibility(excluded_edges=live) if live.size else None


def te_destinations(
    topology, config, targets, allowed, directions, marked_nodes, marks
):
    """Bind a pooled TE policy to delivery endpoints, leaving physical transit alone."""
    marked = set(marked_nodes).intersection(targets)
    if (
        not marked
        or len(targets) < 2
        or not isinstance(config.routing, ngc.CentralizedTE)
    ):
        return targets, config if marks is None else te_config(config, marks)
    egress = topology._egress_edges
    tails = topology._egress_nodes
    support = config.routing.support
    if support is not None:
        from ngraph.analysis.programs import dag_from_edges

        support = dag_from_edges(
            topology.graph, (*support.via_edges(), *(egress[tail] for tail in targets))
        )
    preference = mark_mask(
        topology.graph, allowed, (*directions, *(egress[tail] for tail in marked))
    )
    return tuple(tails[tail] for tail in targets), te_config(
        config, preference, support=support
    )


def hop_prefixes(routing, prefixes):
    """Only hop-by-hop routing reads the cost of a destination prefix."""
    if (
        isinstance(routing, ngc.ShortestPaths)
        and routing.allocation != ngc.RouteAllocation.OPTIMIZED
    ):
        return prefixes
    return ()


class ShortestRoutes:
    """Reverse searches and outgoing next hops for one case and target set."""

    def __init__(self, graph, allowed, marks, targets, prefixes=(), marked_targets=()):
        self.graph = graph
        self.targets = tuple(targets)
        self.prefixes = {node: cost for node, cost in prefixes if node in targets}
        self.starts = graph.edge_sources()
        self.ends = graph.edge_destinations()
        marked = set(marked_targets)
        clear = allowed if marks is None else ngc.Eligibility.intersect(allowed, marks)
        self.tiers = tuple(
            self._find(mask, group)
            for group in (
                tuple(node for node in self.targets if node not in marked),
                tuple(node for node in self.targets if node in marked),
            )
            if group
            for mask in ((clear, allowed) if marks is not None else (allowed,))
        )
        # A hop in a tier never reaches a worse tier. Within the same
        # tier it decreases that search's distance. The concatenated
        # order is therefore downstream first for the installed table.
        reached: set[int] = set()
        order = []
        for tier, _, nodes in self.tiers:
            order.extend(node for node in nodes if node not in reached)
            reached.update(tier)
        self.order = tuple(order)

    def _find(self, mask, targets):
        if not targets:
            return frozenset(), {}, ()
        if targets == self.targets and not self.prefixes:
            search = ngc.spf(
                self.graph,
                targets,
                ngc.SpfOptions(ngc.Direction.REVERSE, eligibility=mask),
            )
            distances = search.costs
            assert distances is not None
            rows = defaultdict(list)
            for raw in search.dag.via_edges():
                edge = int(raw)
                rows[int(self.starts[edge])].append(edge)
            order = sorted(rows, key=lambda node: int(distances[node]))
            reached = frozenset(map(int, np.flatnonzero(distances != ngc.UNREACHABLE)))
            return reached, rows, order

        # A router advertised as a destination starts the reverse search with
        # its prefix metric. That cost is not charged to transit traffic.
        rows = {}
        ends = set(self.targets)
        allowed_nodes = mask.node_allowed()
        allowed_edges = mask.edge_allowed()
        incoming, offsets = self.graph.incoming_edges(), self.graph.incoming_offsets()
        metric = self.graph.edge_costs()
        best = {n: self.prefixes.get(n, 0) for n in targets if allowed_nodes[n]}
        queue = [(cost, n) for n, cost in best.items()]
        heapify(queue)
        order = []
        while queue:
            cost, node = heappop(queue)
            if cost != best[node]:
                continue
            if node in rows:
                order.append(node)
            for raw in incoming[offsets[node] : offsets[node + 1]]:
                edge = int(raw)
                if not allowed_edges[edge]:
                    continue
                source = int(self.starts[edge])
                if source in ends:
                    continue
                distance = cost + int(metric[edge])
                seen = best.get(source)
                if seen is None or distance < seen:
                    best[source] = distance
                    rows[source] = [edge]
                    heappush(queue, (distance, source))
                elif distance == seen:
                    rows[source].append(edge)
        return frozenset(best), rows, order

    def _scores(self, model, available):
        tie = model.tie_break
        capacity = self.graph.edge_capacity_units()
        if tie == ngc.RouteTieBreak.HIGHER_CAPACITY:
            return capacity
        if tie == ngc.RouteTieBreak.HIGHER_AVAILABLE_CAPACITY:
            return available
        if tie == ngc.RouteTieBreak.HIGHER_HEADROOM:
            return tuple(
                Fraction(int(free), int(cap)) if cap else Fraction()
                for free, cap in zip(available, capacity, strict=True)
            )
        return None

    def _choose(self, tree, model, scores):
        _, rows, order = tree
        if model.multipath and model.parallel_edges:
            return rows
        if model.multipath:
            return self._collapse_parallel(rows, scores)
        return self._shortest_hops(rows, order, scores)

    def _collapse_parallel(self, rows, scores):
        chosen = {}
        for node, edges in rows.items():
            best = {}
            for edge in edges:
                end = int(self.ends[edge])
                old = best.get(end)
                key = (0 if scores is None else scores[edge], -edge)
                if old is None or key > old[0]:
                    best[end] = key, edge
            chosen[node] = [edge for _, edge in best.values()]
        return chosen

    def _shortest_hops(self, rows, order, scores, minimum=None):
        hops = dict.fromkeys(self.targets, 0)
        chosen = {}
        for node in order:
            best = min(
                (
                    (hops[int(self.ends[edge])] + 1, edge)
                    for edge in rows[node]
                    if int(self.ends[edge]) in hops
                    and (minimum is None or scores[edge] >= minimum)
                ),
                default=None,
            )
            if best is not None:
                hops[node], edge = best
                chosen[node] = [edge]
        return chosen

    def _scored_path(self, sources, model, scores):
        tier_at = {
            node: i
            for i, (_, rows, _) in reversed(tuple(enumerate(self.tiers)))
            for node in rows
        }
        targets = set(self.targets)
        bottlenecks = {}
        selected = {}
        for source in sources:
            node = source
            previous = None
            shortest: dict[int, list[int]] = {}
            while node not in targets and node in tier_at and node not in selected:
                tier = tier_at[node]
                if tier != previous:
                    if tier not in bottlenecks:
                        _, rows, order = self.tiers[tier]
                        if not model.parallel_edges:
                            rows = self._collapse_parallel(rows, scores)
                        limits = {}
                        for tail in order:
                            limits[tail] = max(
                                min(
                                    scores[edge],
                                    limits.get(int(self.ends[edge]), scores[edge]),
                                )
                                for edge in rows[tail]
                            )
                        bottlenecks[tier] = rows, order, limits
                    rows, order, limits = bottlenecks[tier]
                    # The bottleneck threshold belongs to the whole selected path.
                    # A better drain tier starts a new continuation at this router.
                    shortest = self._shortest_hops(rows, order, scores, limits[node])
                    previous = tier
                selected[node] = shortest[node]
                node = int(self.ends[shortest[node][0]])
        return selected

    def _install(self, model, scores):
        choices = {}
        for tier in reversed(self.tiers):
            choices.update(self._choose(tier, model, scores))
        return choices

    def candidates(self):
        """Every hop on a route of equal metric, in the tier that a router uses."""
        rows = {}
        for _, tier, _ in reversed(self.tiers):
            rows.update(tier)
        return rows

    def next_hops(self, model):
        """Every next hop a router can have.

        A choice by capacity or load depends on the whole path, or on the
        traffic. All the routes it can choose from count then.
        """
        if model.tie_break == ngc.RouteTieBreak.FEWER_HOPS:
            return self._install(model, None)
        return self.candidates()

    def _costs(self, sources, selected, terminal_cost):
        metric = self.graph.edge_costs()
        distance = {
            target: (terminal_cost.get(target, 0),) * 2 for target in self.targets
        }
        for node in self.order:
            if node in selected:
                hops = [
                    (int(metric[e]), distance[int(self.ends[e])])
                    for e in selected[node]
                ]
                distance[node] = (
                    min(cost + lo for cost, (lo, _) in hops),
                    max(cost + hi for cost, (_, hi) in hops),
                )
        return {
            node: lo if lo == hi else None
            for node in sources
            if (bounds := distance.get(node)) is not None
            for lo, hi in (bounds,)
        }

    def physical_costs(self, sources, selected):
        return self._costs(sources, selected, {})

    def bind(self, config, allowed, sources, available):
        """Install the router's own clear hops, or its ordinary hops if unreachable."""
        model = config.routing
        assert isinstance(model, ngc.ShortestPaths)
        scores = self._scores(model, available)
        choices = (
            self._scored_path(sources, model, scores)
            if not model.multipath and scores is not None
            else self._install(model, scores)
        )

        seen = set(sources)
        frontier = list(sources)
        selected = {}
        targets = set(self.targets)
        for source in frontier:
            if source in targets:
                continue
            edges = choices.get(source, ())
            if edges:
                selected[source] = edges
                for edge in edges:
                    end = int(self.ends[edge])
                    if end not in seen:
                        seen.add(end)
                        frontier.append(end)

        path_costs = self._costs(sources, selected, self.prefixes)
        edges = [edge for members in selected.values() for edge in members]
        if not self.prefixes and all(cost is not None for cost in path_costs.values()):
            # Core can reproduce this table on its selected links when all
            # installed walks from a source have the same actual metric.
            excluded = allowed.edge_allowed().copy()
            excluded[edges] = False
            mask = ngc.Eligibility.intersect(
                allowed, self.graph.eligibility(excluded_edges=np.flatnonzero(excluded))
            )
            return config, mask, path_costs, selected

        from ngraph.analysis.programs import dag_from_edges

        dag = dag_from_edges(self.graph, edges)
        if model.allocation == ngc.RouteAllocation.OPTIMIZED:
            # Optimized shortest paths allocate over the selected support,
            # without a fixed split at each intermediate node.
            routing = ngc.CentralizedTE(
                source_allocation=model.source_allocation
                or ngc.SourceAllocation.OPTIMIZED,
                support=dag,
            )
        else:
            program = ngc.ForwardingProgram.from_dag(
                self.graph,
                sources,
                self.targets,
                dag,
                allocation=model.allocation,
                weight_basis=model.weight_basis,
                edge_weights=model.edge_weights,
            )
            routing = ngc.Pinned(program)
        return (
            ngc.FlowPolicyConfig(routing=routing, admission=config.admission),
            allowed,
            path_costs,
            selected,
        )

    def first_hop_topology(self, topology, allowed, selected):
        """Realize the selected DAG for Core's implicit first-hop injection.

        Core only offers this experiment with ShortestPaths. Give every edge
        a positive difference of topological ranks so SPF keeps the full
        installed DAG, even when its actual walk metrics differ.
        """
        ranks = {node: 0 for node in self.targets}
        metrics = {}
        for node in self.order:
            if node in selected:
                children = [
                    (edge, ranks[int(self.ends[edge])]) for edge in selected[node]
                ]
                ranks[node] = max(rank for _, rank in children) + 1
                metrics.update((edge, ranks[node] - rank) for edge, rank in children)
        costs = topology.graph.edge_costs()
        total = topology._cost_sum + sum(
            cost - int(costs[edge]) for edge, cost in metrics.items()
        )
        # The temporary graph only routes on the selected DAG. If re-ranking
        # would overflow the graph sum, lower the unused arcs to unit cost.
        # Each retained rank difference is bounded by the node count, so
        # the resulting sum fits within the Core graph's int32 dimensions.
        weights = (
            {edge: metrics.get(edge, 1) for edge in range(topology.graph.num_edges())}
            if total >= LIMIT
            else metrics
        )
        variant = _case_topology(topology, (), tuple(weights.items()))
        positions = variant._edge_id_by_ref
        route = np.ones(variant.graph.num_edges(), dtype=bool)
        route[[positions[topology.edge_refs[edge]] for edge in metrics]] = False
        removed = [
            positions[topology.edge_refs[edge]]
            for edge in np.flatnonzero(~allowed.edge_allowed())
        ]
        physical_mask = variant.graph.eligibility(
            excluded_nodes=np.flatnonzero(~allowed.node_allowed()),
            excluded_edges=removed,
        )
        return (
            variant,
            physical_mask,
            ngc.Eligibility.intersect(
                physical_mask,
                variant.graph.eligibility(excluded_edges=np.flatnonzero(route)),
            ),
        )
