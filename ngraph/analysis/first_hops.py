"""Keep first-hop injections on their installed directed members."""

from collections import defaultdict
from dataclasses import dataclass
from graphlib import TopologicalSorter

import netgraph_core as ngc

from ngraph.analysis.meshes import MeshDelivery, _shares, _Source
from ngraph.analysis.units import split_units


@dataclass(frozen=True)
class FirstHops:
    """The program and per-member amounts of a first-hop experiment."""

    program: ngc.ForwardingProgram
    order: tuple[int, ...]
    edges: dict[int, tuple[int, ...]]
    injection: dict[int, int]
    weights: dict[int, int] | None

    @classmethod
    def compute(cls, graph, sources, targets, options):
        policy = ngc.FlowPolicy(
            ngc.FlowLedger(graph), sources, targets, options.config, options.eligibility
        )
        result = policy.place(float("inf"), outputs=options.outputs)
        records = policy.records()
        edges = sorted({int(edge) for row in records for edge in row.route.via_edges()})
        topology = TopologicalSorter()
        links = defaultdict(list)
        start, end = graph.edge_sources(), graph.edge_destinations()
        amounts = graph.edge_capacity_units()
        routing = options.config.routing
        weights = None
        if routing.allocation == ngc.RouteAllocation.WEIGHTED:
            values = (
                routing.edge_weights
                if routing.weight_basis == ngc.WeightBasis.EXPLICIT
                else amounts
            )
            weights = {
                edge: int(values[edge]) if amounts[edge] else 0 for edge in edges
            }
        for edge in edges:
            sender, receiver = int(start[edge]), int(end[edge])
            if sender in targets or weights is not None and not weights[edge]:
                continue
            topology.add(receiver, sender)
            links[sender].append(edge)
        order = tuple(topology.static_order())
        reaches = set(targets)
        for node in reversed(order):
            members = [edge for edge in links[node] if int(end[edge]) in reaches]
            links[node] = members
            if members:
                reaches.add(node)
        program = result.program
        assert program is not None
        return result, cls(
            program,
            order,
            {node: tuple(members) for node, members in links.items()},
            {edge: int(amounts[edge]) for root in sources for edge in links[root]},
            weights,
        )

    def deliver(self, graph, mask, available, repair):
        """Split shared transit once, then add the source's attached injections."""
        roots = self.program.sources
        targets = set(self.program.destinations)
        edges_live, nodes_live = mask.edge_allowed(), mask.node_allowed()
        endpoints = graph.edge_destinations()
        incoming = defaultdict(lambda: defaultdict(int))
        carried, dropped = {}, {}
        delivered, source_drops, edge_drops = (
            defaultdict(int),
            defaultdict(int),
            defaultdict(int),
        )
        repair = set(repair)

        def split(count, members):
            if self.weights is None:
                return split_units(count, len(members))
            return _shares(count, [self.weights[edge] for edge in members])

        for node in self.order:
            arrivals = incoming.pop(node, {})
            if node in targets:
                for root, units in arrivals.items():
                    delivered[root] += units
                continue
            members = self.edges.get(node, ())
            own = dict.fromkeys(members, 0)
            if node in roots:
                own.update((edge, self.injection[edge]) for edge in members)
                if not nodes_live[node]:
                    source_drops[node] += sum(own.values())
                    continue
            if not arrivals and not any(own.values()):
                continue
            if node in repair:
                survivors = tuple(edge for edge in members if edges_live[edge])
                if survivors:
                    redirected = sum(
                        own[edge] for edge in members if not edges_live[edge]
                    )
                    members = survivors
                    for edge, units in zip(
                        survivors, split(redirected, survivors), strict=True
                    ):
                        own[edge] += units
            if not members:
                for root, units in arrivals.items():
                    source_drops[root] += units
                continue
            origins = sorted(set(arrivals) | ({node} if node in roots else set()))
            remaining = [arrivals.get(root, 0) for root in origins]
            for edge, transit in zip(
                members, split(sum(remaining), members), strict=True
            ):
                shares = tuple(_shares(transit, remaining))
                for i, units in enumerate(shares):
                    remaining[i] -= units
                offered = [
                    units + (own[edge] if root == node else 0)
                    for root, units in zip(origins, shares, strict=True)
                ]
                units = sum(offered)
                if not units:
                    continue
                held = min(units, int(available[edge])) if edges_live[edge] else 0
                if held:
                    carried[edge] = held
                if held < units:
                    dropped[edge] = units - held
                kept = _shares(held, offered)
                next_hop = incoming[int(endpoints[edge])]
                for root, asked, kept_here in zip(origins, offered, kept, strict=True):
                    if kept_here:
                        next_hop[root] += kept_here
                    edge_drops[root] += asked - kept_here
        by_source = []
        for root in roots:
            amount = sum(self.injection[edge] for edge in self.edges.get(root, ()))
            by_source.append(
                _Source(
                    root,
                    amount,
                    amount,
                    delivered[root],
                    source_drops[root],
                    edge_drops[root],
                )
            )
        return MeshDelivery(
            sum(delivered.values()),
            sum(source_drops.values()),
            tuple(sorted(dropped.items())),
            tuple(sorted(carried.items())),
            tuple(by_source),
            (),
        )
