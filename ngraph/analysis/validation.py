"""Input checks before solving on the prepared graph."""

import netgraph_core as ngc

from ngraph._errors import InputError


def check_config(config: ngc.FlowPolicyConfig, heads: int = 0) -> None:
    """Check configuration combinations that depend on the bound head set."""
    routing = config.routing
    uncontrolled = config.admission == ngc.Admission.LOSSY
    optimized = ngc.SourceAllocation.OPTIMIZED
    weighted = ngc.SourceAllocation.WEIGHTED
    if isinstance(routing, ngc.ShortestPaths):
        source_allocation = routing.source_allocation
        source_path = ("routing", "source_allocation")
        if source_allocation == weighted:
            raise InputError(
                source_path,
                "weighted source allocation requires centralized_te without tunnels",
                "weighted",
            )
        if (
            routing.allocation != ngc.RouteAllocation.OPTIMIZED
            and source_allocation == optimized
        ):
            raise InputError(
                source_path,
                "shortest_paths with allocation: equal or weighted requires source_allocation: equal",
                "optimized",
            )
        if uncontrolled and routing.allocation == ngc.RouteAllocation.OPTIMIZED:
            raise InputError(
                ("admission",),
                "shortest_paths with allocation: optimized requires admission: controlled",
                "none",
            )
        if routing.tie_break != ngc.RouteTieBreak.FEWER_HOPS:
            path = ("routing", "tie_break")
            if routing.multipath and routing.parallel_edges:
                raise InputError(
                    path,
                    "This shortest_paths tie_break requires multipath: false or parallel_edges: false",
                    routing.tie_break.name.lower(),
                )
            if heads > 1 and not routing.multipath:
                raise InputError(
                    path,
                    "shortest_paths with several sources and multipath: false requires tie_break: fewer_hops",
                    routing.tie_break.name.lower(),
                )
    if isinstance(routing, ngc.CentralizedTE):
        if routing.tunnel_count is None and uncontrolled:
            raise InputError(
                ("admission",),
                "centralized_te without tunnels requires admission: controlled",
                "none",
            )
        if (
            routing.tunnel_count is not None
            and heads > 1
            and routing.source_allocation == optimized
        ):
            raise InputError(
                ("routing", "source_allocation"),
                "centralized_te tunnels with several sources require source_allocation: equal",
                "optimized",
            )


def validate_model(topology, config, options=None, *, pairs=()):
    """Check one materialized model with no eligible traffic and no solve."""
    graph = topology.graph
    nothing = graph.eligibility(excluded_nodes=range(graph.num_nodes()))
    if options is None:
        options = ngc.EvaluationOptions(
            config,
            offer=0,
            design_demand=0 if isinstance(config.routing, ngc.DistributedTE) else None,
        )
    checked = ngc.EvaluationOptions(
        config,
        eligibility=nothing,
        offer=options.offer,
        design_demand=options.design_demand,
        cache=options.cache,
    )
    if isinstance(config.routing, ngc.Pinned):
        program = config.routing.program
        ngc.evaluate_demand(graph, program.sources, program.destinations, checked)
    else:
        check_config(config, max((len(src) for src, _ in pairs), default=0))
        ngc.evaluate_pairs(graph, pairs, checked, workers=1)
