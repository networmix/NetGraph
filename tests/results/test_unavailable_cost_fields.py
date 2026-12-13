"""Mixed-cost DAG refusals and tunnel cost distributions."""

import netgraph_core as ngc
import pytest

from ngraph import (
    DirectedLink,
    Flow,
    ForwardingModel,
    InputError,
    Outputs,
    PinnedRoutes,
    RouteSpec,
    Unavailable,
)
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import declared
from tests.prepared import prepare


@pytest.mark.parametrize("analysis_kind", ["placement", "capacity"])
def test_mixed_cost_named_dag_explains_missing_histogram(analysis_kind):
    network = Network(
        ("a", "x", "y", "t"), (0, 1, 0, 2), (1, 3, 2, 3), (4, 4, 4, 4), (1, 1, 2, 2)
    )
    edges = tuple(DirectedLink(i, (0, 1, 0, 2)[i]) for i in range(4))
    model = ForwardingModel(
        PinnedRoutes(("r",)),
        supports={"s": edges},
        routes={"r": RouteSpec(support="s", head=0)},
    )
    load = Demand("load", 4, Flow((0,), (3,)), forwarding=declared(model))
    context = prepare(network, demands={"load": (load,)}, units=UnitsSettings(1))
    if analysis_kind == "placement":
        query = PlacementQuery("load")
        assert query.run(context, workers=1).delivered.tolist() == [[4]]
        with pytest.raises(InputError) as failure:
            query.run(context, workers=1, outputs=Outputs(cost_distribution=True))
        assert failure.value.path == ("outputs", "cost_distribution")
        assert failure.value.reason == (
            "case 0: demand 'load': pinned DAG forwarding does not expose final path attribution "
            "for all delivered traffic"
        )
    else:
        result = CapacityQuery((Flow((0,), (3,)),), model, offer=4).run(
            context, workers=1, outputs=Outputs(cost_distribution=True)
        )
        assert result.delivered.tolist() == [[4]]
        assert result.outputs.cost_distribution[0, 0] == Unavailable("mixed_cost_dag")
        with pytest.raises(ValueError):
            result.outputs.cost_distribution[0, 0] = Unavailable("unsupported_model")


@pytest.mark.parametrize("analysis_kind", ["placement", "capacity"])
def test_equal_controller_decomposition_has_supported_path_costs(analysis_kind):
    network = Network(("a", "t"), (0,), (1,), (4,), (2,))
    config = ngc.FlowPolicyConfig(
        routing=ngc.CentralizedTE(source_allocation=ngc.SourceAllocation.EQUAL)
    )
    load = Demand("load", 4, Flow((0,), (1,)), forwarding=declared(config))
    context = prepare(network, demands={"load": (load,)}, units=UnitsSettings(1))
    if analysis_kind == "placement":
        result = PlacementQuery("load").run(
            context,
            workers=1,
            outputs=Outputs(
                cost=True, cost_distribution=True, by_tunnel=True, drops_by_edge=True
            ),
        )
    else:
        result = CapacityQuery((Flow((0,), (1,)),), declared(config), offer=4).run(
            context,
            workers=1,
            outputs=Outputs(cost=True, cost_distribution=True, by_tunnel=True),
        )
    assert result.delivered.tolist() == [[4]]
    assert result.outputs.cost[0, 0] == 8
    (tunnel,) = result.outputs.by_tunnel[0, 0]
    assert tunnel.delivered == 4
    report = result.outputs.cost_distribution[0, 0]
    assert (
        report.kind == "delivered_by_path_cost"
        and report.cost_domain == "physical_network"
    )
    assert [
        (item.cost, item.physical_path_cost, item.delivered_units)
        for item in report.bins
    ] == [(2, 2, 4)]


@pytest.mark.parametrize("analysis_kind", ["placement", "capacity"])
@pytest.mark.parametrize(
    ("capacity_", "volume", "joined", "bins"),
    [
        # Capacity 1, design and offer 2: each tunnel is sized 1. The first takes the
        # cost-2 route and holds it, so the second is routed on the residual over the
        # cost-3 route. Bins (2, 1) and (3, 1), total cost 5; binning by the minimum
        # route cost would give (2, 2).
        (1, 2, [(2, 1), (3, 1)], [(2, 2, 1), (3, 3, 1)]),
        # Capacity 2, design and offer 3: H(3, [1, 1]) sizes the tunnels 2 and 1. The
        # first reserves the cost-2 route's 2, the second the cost-3 route's 1. The
        # deliveries differ, so swapping the tunnels' costs would give (2, 1), (3, 2).
        (2, 3, [(2, 2), (3, 1)], [(2, 2, 2), (3, 3, 1)]),
    ],
)
def test_two_t1_tunnels_report_one_bin_per_tunnel_path_cost(
    analysis_kind, capacity_, volume, joined, bins
):
    # Routes s-x-t (cost 1 + 1) and s-y-t (cost 1 + 2); T1 with two tunnels, q = 1.
    # (T1 records no native total cost; the bins carry it.)
    network = Network(
        ("s", "x", "y", "t"),
        (0, 1, 0, 2),
        (1, 3, 2, 3),
        (capacity_, capacity_, capacity_, capacity_),
        (1, 1, 1, 2),
    )
    config = ngc.FlowPolicyConfig(
        routing=ngc.DistributedTE(ngc.TunnelCount(2)), admission=ngc.Admission.LOSSY
    )
    load = Demand("load", volume, Flow((0,), (3,)), forwarding=declared(config))
    context = prepare(network, demands={"load": (load,)}, units=UnitsSettings(1))
    if analysis_kind == "placement":
        result = PlacementQuery("load").run(
            context,
            workers=1,
            outputs=Outputs(
                cost=True,
                cost_distribution=True,
                forwarding=True,
                by_tunnel=True,
                drops_by_edge=True,
            ),
        )
    else:
        result = CapacityQuery(
            (Flow((0,), (3,)),), declared(config), offer=volume, design_demand=volume
        ).run(
            context,
            workers=1,
            outputs=Outputs(
                cost=True, cost_distribution=True, forwarding=True, by_tunnel=True
            ),
        )
    (installed,) = result.outputs.forwarding
    costs = {t.entry_id: t.path_cost for t in installed.programs[0].tunnels}
    observed = sorted(
        (costs[t.entry_id], t.delivered) for t in result.outputs.by_tunnel[0, 0]
    )
    assert result.delivered.tolist() == [[volume]]
    assert result.outputs.cost[0, 0] == Unavailable("inapplicable")
    assert observed == joined
    report = result.outputs.cost_distribution[0, 0]
    assert report.kind == "delivered_by_path_cost"
    assert [
        (item.cost, item.physical_path_cost, item.delivered_units)
        for item in report.bins
    ] == bins
    assert sum(item.cost * item.delivered_units for item in report.bins) == sum(
        c * d for c, d in joined
    )
