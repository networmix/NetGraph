"""Compact summaries and native detail selection preserve the same observations."""

import pytest

import ngraph as t3api
from ngraph import Case, Flow, Outputs
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import declared
from tests.placement_fixture import placement_readings
from tests.prepared import MaxFlow, prepare, run_scale

PAIR = (Flow((0,), (1,)),)


def prepared(*, pooled=False):
    net = Network(
        ("a", "t", "spare") if pooled else ("a", "t"),
        (0,),
        (1,),
        (32,),
        (3,),
        node_switchover=(False, False, False) if pooled else (False, False),
    )
    model = (
        t3api.Mesh("te-16", 16, t3api.CentralizedTE("optimized", prefer_headroom=True))
        if pooled
        else t3api.ForwardingModel(t3api.CentralizedTE("optimized"))
    )
    demand = Demand(
        "load|0",
        16,
        Flow((0, 2) if pooled else (0,), (1,)),
        forwarding=declared(model),
    )
    return prepare(net, demands={"load": (demand,)}, units=UnitsSettings(1))


def observed(kind, details, *, flags=False, costs=False):
    p = prepared(pooled=kind == "pool")
    value = PlacementQuery("load").run(
        p,
        workers=1,
        outputs=Outputs(
            edge_flows=flags,
            min_cut=flags,
            cost_distribution=costs,
            by_source=details,
            plan=kind == "pool",
            drops_by_edge=True,
        ),
    )
    row = placement_readings(p, "load", value).rows[0]
    return value, row, row.result


@pytest.mark.parametrize("kind", ["placement", "pool"])
@pytest.mark.parametrize("details", [False, True])
def test_compact_and_detailed_rows_keep_native_values_and_pool_cost_domain(
    kind, details
):
    value, row, native = observed(kind, details)
    if kind in ("placement", "pool"):
        assert (value.outputs.by_source is not None) is details
    else:
        assert value.outputs.details is details
    assert sum(units for _, units in native.edge_drops) == native.source_drops == 0
    assert native.delivered == (16 if kind in ("placement", "pool") else 32)
    if row is not None:
        if kind == "pool":
            assert row.pool.head.owner == 0
            assert row.pool.physical_sources == ("a", "spare")
            assert row.pool.synthetic_ingress_cost == 1
        else:
            assert row.pool is None
    assert (native.by_source is not None) is details
    if details:
        assert native.by_source[0].delivered == native.delivered
    assert (native.plan is not None) == (kind == "pool")


@pytest.mark.parametrize("details", [False, True])
@pytest.mark.parametrize("flags", [False, True])
@pytest.mark.parametrize("costs", [False, True])
def test_detail_native_flags_and_cost_report_are_independent(details, flags, costs):
    result = MaxFlow(PAIR).run(
        prepared(),
        outputs=Outputs(
            edge_flows=flags, min_cut=flags, by_source=details, cost_distribution=costs
        ),
    )
    ((row,),) = result.rows
    assert (row.result.by_source is not None) is details
    assert (row.result.min_cut is not None) is flags
    assert (row.result.edge_flows is not None) is flags
    assert (row.cost_distribution is not None) is costs
    assert (row.result.delivered, row.total_cost) == (32, 96)


@pytest.mark.parametrize("details", [False, True])
@pytest.mark.parametrize("retained", [False, True])
def test_max_scale_details_do_not_change_probe_retention(details, retained):
    p = prepared()
    (value,) = run_scale(
        MaxScaleQuery("load"),
        p,
        outputs=Outputs(by_source=details),
        probe_results=retained,
    )
    assert (value.probes is not None) is retained
    assert (value.best.outputs.by_source is not None) is details
    assert all(
        (probe.outputs.by_source is not None) is details
        for probe in (value.probes or {}).values()
    )


@pytest.mark.parametrize("bad", [None, 0, 1, "true", [], {}])
def test_query_details_requires_actual_boolean(bad):
    with pytest.raises((TypeError, ValueError), match="by_source"):
        Outputs(by_source=bad)


@pytest.mark.parametrize("details", [False, True])
def test_computation_and_replay_follow_detail_selection(details):
    p = prepared()
    cases = (Case(), Case(links=(0,)))
    outputs = Outputs(by_source=details)
    q = PlacementQuery("load")
    computed = q.run(p, cases=cases, outputs=outputs)
    source = q.run(p, outputs=Outputs(forwarding=True)).outputs.forwarding[0]
    kept = source._run(cases=cases, outputs=outputs)
    for result in (computed, kept):
        assert result.delivered.tolist() == [[16], [0]]
        assert (result.outputs.by_source is not None) is details
        if details:
            assert [
                entries[0].delivered for entries in result.outputs.by_source[:, 0]
            ] == [16, 0]
