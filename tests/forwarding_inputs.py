"""Express the routing options shared with independent Core test oracles."""

import netgraph_core as core

import ngraph as ng

OPTIMIZED = ng.ForwardingModel(ng.CentralizedTE("optimized"))


def declared(config):
    """Build the public operand for a fixture that also uses Core's evaluator.

    Only graph-independent routing options cross here. A captured program or
    graph-bound support must be expressed as physical routes in the test.
    """
    if not isinstance(config, core.FlowPolicyConfig):
        return config
    routing = config.routing
    admission = "controlled" if config.admission == core.Admission.LOSSLESS else "none"
    if isinstance(routing, core.ShortestPaths):
        assert routing.edge_weights is None
        allocation = routing.allocation.name.lower()
        sources = routing.source_allocation
        return ng.ForwardingModel(
            ng.ShortestPaths(
                allocation,
                None if sources is None else sources.name.lower(),
                tie_break=routing.tie_break.name.lower(),
                multipath=routing.multipath,
                parallel_edges=routing.parallel_edges,
            ),
            admission,
        )
    if isinstance(routing, core.DistributedTE):
        assert routing.min_unreserved_bandwidth == 0
        bound = routing.cost_ceiling
        return ng.Mesh(
            "distributed-fixture",
            routing.tunnel_count.per_head,
            ng.DistributedTE(
                max_metric=bound.cost if isinstance(bound, core.AbsoluteCost) else None,
                max_stretch=bound.factor
                if isinstance(bound, core.CostStretch)
                else None,
                tie_break=routing.tie_break.name.lower(),
                parallel_edges=routing.parallel_edges,
            ),
            admission=admission,
        )
    if isinstance(routing, core.CentralizedTE):
        assert routing.support is None
        weights = routing.source_weights
        policy = ng.CentralizedTE(
            routing.source_allocation.name.lower(),
            None if weights is None else dict(enumerate(weights)),
            prefer_headroom=routing.prefer_headroom,
        )
        count = routing.tunnel_count
        if count is None:
            return ng.ForwardingModel(policy, admission)
        return ng.Mesh(
            f"centralized-fixture-{count.per_head}",
            count.per_head,
            policy,
            up_to=count.up_to,
            admission=admission,
        )
    raise AssertionError("write this fixture's pinned program as physical routes")
