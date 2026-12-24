"""Opt-in exact path-cost bins or native marginal-cost pieces."""

from collections.abc import Mapping

from netlab_model import (
    DeliveredByPathCost,
    PathCostBin,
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
