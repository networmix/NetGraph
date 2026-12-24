"""Call-local graphs, exact units, pool identities and physical snapshots."""

from dataclasses import replace
from fractions import Fraction

import netgraph_core as core
import pytest

import ngraph as ng
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from ngraph.results import InputConstraint
from tests.prepared import prepare, run_scale
from tests.prepared import prepare as ng_prepare

UNIT = UnitsSettings(1, Fraction(1, 1000))
OUT = core.OutputOptions(
    edge_flows=True, residual=True, saturated_boundary_edges=True, program=True
)


def network(nodes, links):
    return Network(
        nodes,
        tuple(a for a, _, _ in links),
        tuple(b for _, b, _ in links),
        tuple(c for _, _, c in links),
        (1,) * len(links),
    )


def mesh(count=1, *, lossy=False, headroom=False):
    return ng.Mesh(
        "m",
        count,
        ng.CentralizedTE("optimized", prefer_headroom=headroom),
        admission="none" if lossy else "controlled",
    )


MESH_OUTPUTS = ng.Outputs(edge_flows=True, forwarding=True, plan=True)


def test_boundary_respects_delivered_case_and_ordered_row_snapshot():
    net = Network(
        ("A", "T", "X", "I"),
        (0, 0),
        (1, 2),
        (2, 2),
        (1, 1),
        node_switchover=(False,) * 4,
    )
    flow = ng.Flow((0, 3), (1,))
    filled = Demand("x", 2, ng.Flow((0,), (2,)), ng.ForwardingModel(ng.ShortestPaths()))
    pooled = Demand("m", 2, flow, mesh())
    p = ng_prepare(
        net, demands={"d": (filled, pooled), "reverse": (pooled, filled)}, units=UNIT
    )
    options = ng.Outputs(forwarding=True, saturated_boundary_edges=True)
    cases = (ng.Case(), ng.Case(nodes=(0,)))
    query = PlacementQuery("d")
    computed = query.run(p, cases=cases, outputs=options)
    row = next(i for i, leaf in enumerate(computed.rows) if leaf.demand == "m")
    expected = (ng.DirectedLink(0, 0), ng.DirectedLink(1, 0))
    assert computed.outputs.saturated_boundary_edges[0, row] == expected
    assert computed.delivered[1, row] == 0
    assert computed.outputs.saturated_boundary_edges[1, row] == ()
    installed = computed.outputs.forwarding[0]
    assert isinstance(installed, ng.Forwarding)
    delivery = installed._run(
        cases=cases[1:], outputs=replace(options, forwarding=False)
    )
    assert delivery.delivered[0, row] == 0
    assert delivery.outputs.saturated_boundary_edges[0, row] == ()
    reordered = PlacementQuery("reverse").run(p, outputs=options)
    other_row = next(i for i, leaf in enumerate(reordered.rows) if leaf.demand == "m")
    assert reordered.outputs.saturated_boundary_edges[0, other_row] == expected


def test_unpooled_stale_cannot_walk_across_failed_link():
    net = network(("A", "B", "T"), ((0, 1, 4), (1, 2, 2), (0, 2, 2)))
    model = ng.ForwardingModel(ng.ShortestPaths())
    demands = (
        Demand("b", 2, ng.Flow((1,), (2,)), model),
        Demand("a", 2, ng.Flow((0,), (2,)), model),
    )
    p = ng_prepare(net, demands={"d": demands}, units=UNIT)
    opts = ng.Outputs(saturated_boundary_edges=True, forwarding=True)
    fit = PlacementQuery("d")
    cut = ng.Case(links=(0,))
    computed = fit.run(p, cases=(cut,), outputs=opts)
    (installed,) = fit.run(p, outputs=opts).outputs.forwarding
    assert isinstance(installed, ng.Forwarding)
    replayed = installed._run(cases=(cut,), outputs=replace(opts, forwarding=False))
    row = next(i for i, leaf in enumerate(computed.rows) if leaf.demand == "a")
    for result in (computed, replayed):
        assert result.outputs.saturated_boundary_edges[0, row] == (
            ng.DirectedLink(2, 0),
        )


def test_placement_scale_changes_ingress_only_for_lossy_rows():
    net = network(("A", "T", "I"), ((0, 1, 2**60),))
    flow = ng.Flow((0, 2), (1,))
    p = ng_prepare(net, demands={"d": (Demand("a", 2**60, flow, mesh()),)}, units=UNIT)
    question = PlacementQuery("d", scale=2)
    assert question.run(p).delivered.tolist() == [[2**60]]
    lossy = prepare(
        p.network,
        units=UnitsSettings(p.q),
        demands={"lossy": (Demand("a", 2**59, flow, mesh(lossy=True)),)},
    )
    with pytest.raises(ng.UnitRangeError) as err:
        PlacementQuery("lossy", scale=4).run(lossy)
    assert (err.value.path, err.value.units) == (("query", "scale"), 3 * 2**61)


def test_units_report_is_exact():
    net = network(("A", "T", "I"), ((0, 1, 2),))
    p = ng_prepare(net, units=UNIT)
    report = p.units_report
    assert report.q == Fraction(1) and isinstance(report.q, Fraction)
    assert report.precision == Fraction(1, 1000)
    assert report.input_convention == "offer_up_capacity_down"
    assert report.input_bound == InputConstraint(
        ("network", "link_capacity", 0), Fraction(2), Fraction(1, 500), False
    )
    assert report.split_bound.count == Fraction(13, 4)
    assert report.split_bound.group is None
    assert report.split_bound.path == report.input_bound.path


@pytest.mark.parametrize("boundary", [False, True])
def test_max_scale_retains_physical_tunnel_cost(boundary):
    net = Network(("S1", "S2", "T"), (0, 1), (2, 2), (16, 32), (1, 3))
    roster = (Demand("load", 8, ng.Flow((0, 1), (2,)), mesh(2)),)
    prepared = ng_prepare(net, demands={"d": roster}, units=UNIT)
    outputs = ng.Outputs(plan=True, saturated_boundary_edges=boundary)
    (search,) = run_scale(
        MaxScaleQuery("d"),
        prepared,
        up_to=2,
        outputs=outputs,
    )
    assert search.scale == 2 and search.best.delivered.tolist() == [[16]]
    # Two LSPs both use the physical one-metric path; ingress is synthetic.
    assert search.best.outputs.plan[0, 0].total_tunnel_cost == 2


def test_pool_owner_counts_unpooled_rows_before_it():
    net = network(("A", "B", "T", "C"), ((0, 2, 12), (1, 2, 12), (3, 2, 12)))
    routing = mesh(2)
    single = ng.Flow((3,), (2,))
    shared = ng.Flow((0, 1), (2,))
    prepared = ng_prepare(
        net,
        units=UNIT,
        demands={
            "d": tuple(
                Demand(name, 2, flow, routing)
                for name, flow in (
                    ("single", single),
                    ("first", shared),
                    ("second", shared),
                )
            )
        },
    )
    placed = PlacementQuery("d").run(prepared, outputs=ng.Outputs(plan=True))
    assert [row.demand for row in placed.rows] == ["single", "first", "second"]
    # The placement shares one optimized pair.
    assert set(placed.ingress) == {ng.SyntheticIngress(1, source) for source in (0, 1)}
    assert [plan.heads_with_capacity for plan in placed.outputs.plan[0]] == [
        (3,),
        (ng.PoolHead(1),),
        (ng.PoolHead(1),),
    ]
