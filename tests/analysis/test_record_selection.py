"""Cost reports read selected source rows and live programs without native records."""

import netgraph_core as ngc
import pytest

from ngraph import Flow, Outputs
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model.demand import Demand
from tests.forwarding_inputs import declared
from tests.placement_fixture import network_of
from tests.prepared import prepare


@pytest.mark.parametrize("costs", [False, True])
@pytest.mark.parametrize(
    "kind",
    [
        "split",
        "optimized_spf",
        "residual",
        "t1",
        "t2",
        "equal",
        "weighted",
        "optimized",
    ],
)
def test_report_record_selection_has_numerical_and_getter_controls(
    kind, costs, monkeypatch
):
    if kind == "t1":
        model = ngc.DistributedTE(ngc.TunnelCount(1))
    elif kind in ("t2", "equal", "weighted", "optimized"):
        model = ngc.CentralizedTE(
            source_allocation=(
                ngc.SourceAllocation.OPTIMIZED
                if kind == "optimized"
                else ngc.SourceAllocation.WEIGHTED
                if kind == "weighted"
                else ngc.SourceAllocation.EQUAL
            ),
            source_weights=[1, 0, 0] if kind == "weighted" else None,
            tunnel_count=ngc.TunnelCount(1) if kind == "t2" else None,
        )
    else:
        model = ngc.ShortestPaths(
            allocation=(
                ngc.RouteAllocation.OPTIMIZED
                if kind == "optimized_spf"
                else ngc.RouteAllocation.WEIGHTED
                if kind == "residual"
                else ngc.RouteAllocation.EQUAL
            ),
            weight_basis=ngc.WeightBasis.RESIDUAL_SNAPSHOT
            if kind == "residual"
            else None,
        )
    network = network_of((("s", "x", 8, 1), ("x", "t", 8, 2)))
    spec = Demand(
        "load",
        4,
        Flow((0,), (1,)),
        forwarding=declared(ngc.FlowPolicyConfig(routing=model)),
    )
    prepared = prepare(network, demands={"load": (spec,)}, units=UnitsSettings(1))
    original = ngc.FlowPolicy.records
    calls = []

    def records(owner):
        calls.append(owner)
        return original(owner)

    monkeypatch.setattr(ngc.FlowPolicy, "records", records)
    result = PlacementQuery("load").run(
        prepared,
        workers=2,
        outputs=Outputs(cost_distribution=costs),
    )
    assert result.delivered.tolist() == [[4]]
    assert result.reference.tolist() == [4]
    assert result.source_drops.tolist() == result.edge_drops.tolist() == [[0]]
    assert calls == []
    assert result.outputs.by_source is None
    assert result.outputs.forwarding is None
    report = (
        None
        if result.outputs.cost_distribution is None
        else result.outputs.cost_distribution[0, 0]
    )
    if not costs:
        assert report is None
    else:
        assert report is not None and report.kind == "delivered_by_path_cost"
        assert [
            (item.cost, item.physical_path_cost, item.delivered_units)
            for item in report.bins
        ] == [(3, 3, 4)]
