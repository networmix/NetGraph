"""Input checks before solving on the prepared graph."""

from typing import TYPE_CHECKING

import netgraph_core as ngc

from ngraph._errors import InputError

if TYPE_CHECKING:
    from ngraph.analysis.flow_results import Outputs


def check_capacity_readings(outputs: "Outputs") -> None:
    """Reject placement-only readings of independent capacity pairs."""
    if outputs.delay_distribution:
        raise InputError(
            ("outputs", "delay_distribution"),
            "independent capacity pairs have no delivered path delay reading",
            True,
        )
    if outputs.loads:
        raise InputError(
            ("outputs", "loads"),
            "rows are independent here; read edge_flows per row",
            True,
        )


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
                "weighted source allocation requires uncounted CentralizedTE",
                "weighted",
            )
        if (
            routing.allocation != ngc.RouteAllocation.OPTIMIZED
            and source_allocation == optimized
        ):
            raise InputError(
                source_path,
                "ShortestPaths with EQUAL or WEIGHTED requires source_allocation=EQUAL",
                "optimized",
            )
        if uncontrolled and routing.allocation == ngc.RouteAllocation.OPTIMIZED:
            raise InputError(
                ("admission",),
                "ShortestPaths OPTIMIZED requires admission=LOSSLESS",
                "none",
            )
        if routing.tie_break != ngc.RouteTieBreak.FEWER_HOPS:
            path = ("routing", "tie_break")
            if routing.multipath and routing.parallel_edges:
                raise InputError(
                    path,
                    "ShortestPaths tie_break requires multipath=False or parallel_edges=False",
                    routing.tie_break.name.lower(),
                )
            if heads > 1 and not routing.multipath:
                raise InputError(
                    path,
                    "ShortestPaths with multiple input sources requires tie_break=FEWER_HOPS when multipath=False",
                    routing.tie_break.name.lower(),
                )
    if isinstance(routing, ngc.CentralizedTE):
        if routing.tunnel_count is None and uncontrolled:
            raise InputError(
                ("admission",),
                "CentralizedTE without tunnel_count requires admission=LOSSLESS",
                "none",
            )
        if (
            routing.tunnel_count is not None
            and heads > 1
            and routing.source_allocation == optimized
        ):
            raise InputError(
                ("routing", "source_allocation"),
                "CentralizedTE with tunnel_count and several sources requires source_allocation=EQUAL",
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
