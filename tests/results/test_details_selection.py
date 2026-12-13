"""Compact summaries and native detail selection preserve the same observations."""

import pytest

import ngraph as t3api
from ngraph import Case, Flow, Outputs
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import OPTIMIZED, declared
from tests.placement_fixture import placement_readings
from tests.prepared import prepare, run_scale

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


def _capacity(details, *, flags=False, costs=False):
    return CapacityQuery(PAIR, OPTIMIZED).run(
        prepared(),
        workers=1,
        outputs=Outputs(
            edge_flows=flags,
            min_cut=flags,
            by_source=details,
            cost=True,
            cost_distribution=costs,
        ),
    )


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


@pytest.mark.parametrize("kind", ["capacity", "placement", "pool"])
@pytest.mark.parametrize("details", [False, True])
def test_compact_and_detailed_rows_keep_native_values_and_pool_cost_domain(
    kind, details
):
    if kind == "capacity":
        result = _capacity(details)
        assert result.delivered.tolist() == [[32]]
        assert result.source_drops.tolist() == result.edge_drops.tolist() == [[0]]
        assert not result.ingress and result.outputs.plan is None
        assert (result.outputs.by_source is not None) is details
        if details:
            (source,) = result.outputs.by_source[0, 0]
            assert source.delivered == 32
        return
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
    result = _capacity(details, flags=flags, costs=costs)
    assert (result.outputs.by_source is not None) is details
    assert (result.outputs.min_cut is not None) is flags
    assert (result.outputs.edge_flows is not None) is flags
    assert (result.outputs.cost_distribution is not None) is costs
    assert result.outputs.cost[0, 0] == 96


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


@pytest.mark.parametrize("details", [False, True])
def test_compact_loss_totals_are_observed_exactly(details):
    net = Network(("a", "b", "t"), (0, 1), (1, 2), (10, 4), (1, 1))
    p = prepare(net, units=UnitsSettings(1))
    value = CapacityQuery(
        (Flow((0,), (2,)),),
        forwarding=t3api.ForwardingModel(t3api.ShortestPaths(), admission="none"),
        offer=10,
    ).run(
        p,
        workers=1,
        outputs=Outputs(
            by_source=details,
            by_tunnel=details,
            plan=details,
            calls=details,
            drops_by_edge=details,
        ),
    )
    assert value.requested.tolist() == [[10]]
    assert value.admission == ("none",)
    assert value.delivered.tolist() == [[4]]
    assert value.source_drops.tolist() == [[0]]
    assert value.edge_drops.tolist() == [[6]]
    if details:
        assert value.outputs.drops_by_edge[0, 0] == (
            t3api.EdgeAmount(t3api.DirectedLink(1, 1), 6),
        )
    else:
        assert value.outputs.drops_by_edge is None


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
