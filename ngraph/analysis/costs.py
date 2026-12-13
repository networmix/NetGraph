"""Opt-in exact path-cost bins or native marginal-cost pieces."""

from collections import defaultdict
from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

import netgraph_core as ngc
import numpy as np
from netlab_model import (
    DeliveredByPathCost,
    MarginalCostBin,
    MarginalCurve,
    PathCostBin,
)

from ngraph.analysis.topology import _Topology
from ngraph.results import CostReport, CostUnavailableReason


def uses_marginal_curve(model) -> bool:
    """An unrestricted optimized controller reports marginal costs, not tunnels."""
    return (
        isinstance(model, ngc.CentralizedTE)
        and model.tunnel_count is None
        and model.support is None
        and model.source_allocation == ngc.SourceAllocation.OPTIMIZED
    )


def path_cost_report(bins: Mapping[int, int], *, pooled: bool) -> DeliveredByPathCost:
    """Publish nonempty bins in cost order, excluding the pool's virtual hop from physical cost."""
    return DeliveredByPathCost(
        "analysis_graph" if pooled else "physical_network",
        tuple(
            PathCostBin(cost, cost - int(pooled), delivered)
            for cost, delivered in sorted(bins.items())
        ),
    )


def cost_distribution(
    topology: _Topology,
    config: ngc.FlowPolicyConfig,
    result: ngc.PlacementResult,
    destinations,
    mask: ngc.Eligibility,
    *,
    pool=None,
    program=None,
    shortest_costs=None,
    terminal_cost=False,
) -> tuple[
    CostReport | None, Mapping[Literal["cost_distribution"], CostUnavailableReason]
]:
    """Project an independent capacity pair's requested path or marginal costs."""
    model = config.routing
    domain: Literal["analysis_graph", "physical_network"] = (
        "analysis_graph" if pool is not None else "physical_network"
    )
    if uses_marginal_curve(model):
        curve = result.marginal_cost_curve
        if curve is None and result.delivered:
            raise ValueError(
                "cost_distribution: unrestricted controller omitted its curve"
            )
        return MarginalCurve(
            domain,
            tuple(
                MarginalCostBin(cost - terminal_cost, units)
                for cost, units in (curve or ())
            ),
        ), MappingProxyType({})
    bins = defaultdict(int)
    if isinstance(model, ngc.ShortestPaths):
        # Native cost-only SPF supplies the cost, without placing traffic again.
        costs = shortest_costs
        if costs is None:
            search = ngc.spf(
                topology.graph,
                destinations,
                ngc.SpfOptions(ngc.Direction.REVERSE, eligibility=mask),
            )
            costs = search.costs
        assert costs is not None
        sources = result.by_source
        if sources is None:
            raise ValueError(
                "cost_distribution: shortest-path source rows were not requested"
            )
        for source in sources:
            delivered = source.delivered
            if delivered:
                value = (
                    int(costs[source.source])
                    if isinstance(costs, np.ndarray)
                    else costs.get(source.source, ngc.UNREACHABLE)
                )
                if value is None:
                    return None, MappingProxyType(
                        {"cost_distribution": "mixed_cost_dag"}
                    )
                cost = int(value)
                if cost == ngc.UNREACHABLE:
                    raise ValueError(
                        "cost_distribution: positive source delivery has no route cost"
                    )
                bins[cost] += delivered
    else:
        tunnels = program.tunnels if program is not None else ()
        costs = {tunnel.entry_id: tunnel.path_cost for tunnel in tunnels}
        flows = result.by_tunnel
        accounted = 0
        for flow in flows:
            delivered = flow.delivered
            if not delivered:
                continue
            cost = costs.get(flow.entry_id)
            if cost is None:
                raise ValueError(
                    f"cost_distribution: positive entry {flow.entry_id} delivery has no path cost"
                )
            bins[cost - terminal_cost] += delivered
            accounted += delivered
        if accounted != result.delivered:
            reason = (
                "mixed_cost_dag"
                if isinstance(model, ngc.Pinned)
                else "unsupported_model"
            )
            return None, MappingProxyType({"cost_distribution": reason})
    return path_cost_report(bins, pooled=pool is not None), MappingProxyType({})
