"""Call-local graphs, exact units, pool identities and physical snapshots."""

from dataclasses import replace
from fractions import Fraction

import netgraph_core as core
import pytest

import ngraph as ng
from ngraph.analysis import topology
from ngraph.analysis.capacity import CapacityQuery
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


@pytest.mark.parametrize("offer", [58, 59])
def test_headroom_compares_physical_links_only(offer):
    net = network(("S0", "S1", "T", "X"), ((0, 2, 10), (1, 2, 30), (0, 3, 1000)))
    flow = ng.Flow((0, 1), (2,))
    question = CapacityQuery(
        (flow,), mesh(2, headroom=True), offer=offer, design_demand=2
    )
    expected = ((ng.SyntheticIngress(0, 1), ng.DirectedLink(1, 1)),) * 2
    for plans in ((), (question,), (question, replace(question, offer=10**6))):
        prepared = ng_prepare(net, queries=plans, units=UNIT)
        result = question.run(prepared, outputs=MESH_OUTPUTS)
        (installed,) = result.outputs.forwarding
        assert tuple(t.hops for t in installed.programs[0].tunnels) == expected
        assert result.delivered.tolist() == [[30]]
        assert result.outputs.plan[0, 0].headroom_penalty == 3 * 2**32 // 30


def test_equal_physical_links_do_not_prefer_source_with_dead_end():
    net = network(("A", "B", "T", "X"), ((0, 2, 10), (1, 2, 10), (1, 3, 4)))
    flow = ng.Flow((0, 1), (2,))
    question = CapacityQuery((flow,), mesh(headroom=True), offer=1, design_demand=1)
    values = []
    for plans in ((), (question,), (question, replace(question, offer=100))):
        context = ng_prepare(net, queries=plans, units=UNIT)
        result = question.run(context, outputs=MESH_OUTPUTS)
        (installed,) = result.outputs.forwarding
        plan = result.outputs.plan[0, 0]
        values.append(
            (
                result.delivered.tolist(),
                result.outputs.edge_flows.links.tolist(),
                result.outputs.edge_flows.ingress.tolist(),
                tuple(t.hops for t in installed.programs[0].tunnels),
                plan.headroom_penalty,
            )
        )
        assert result.delivered.tolist() == [[1]]
        assert plan.headroom_penalty == 2**32 // 10

    assert values[0] == values[1] == values[2]


def test_full_ingress_reports_physical_drop_and_boundary():
    net = network(("A", "T", "I"), ((0, 1, 2),))
    flow = ng.Flow((0, 2), (1,))
    p = ng_prepare(net, units=UNIT)
    result = CapacityQuery((flow,), mesh(lossy=True), offer=12, design_demand=12).run(
        p,
        outputs=ng.Outputs(
            edge_flows=True, drops_by_edge=True, saturated_boundary_edges=True
        ),
    )
    assert result.delivered.tolist() == [[2]]
    assert result.outputs.edge_flows.links[0, 0].tolist() == [[2, 0]]
    assert result.ingress == (ng.SyntheticIngress(0, 0), ng.SyntheticIngress(0, 2))
    assert result.outputs.edge_flows.ingress.tolist() == [[[12, 0]]]
    assert result.outputs.drops_by_edge[0, 0] == (
        ng.EdgeAmount(ng.DirectedLink(0, 0), 10),
    )
    assert result.outputs.saturated_boundary_edges[0, 0] == (ng.DirectedLink(0, 0),)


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


@pytest.mark.parametrize("field", ["nodes", "edges"])
def test_synthetic_exclusion_names_physical_replacement(field):
    case = (
        ng.Case(nodes=(ng.PoolHead(0),))
        if field == "nodes"
        else ng.Case(edges=(ng.SyntheticIngress(0, 0),))
    )
    p = ng_prepare(network(("A", "T", "I"), ((0, 1, 2),)), units=UNIT)
    query = CapacityQuery((ng.Flow((0, 2), (1,)),), mesh())
    assert query.run(p).delivered[0, 0] == 2
    with pytest.raises(ng.InputTypeError, match="name the physical source node") as err:
        query.run(p, cases=(case,))
    assert err.value.path == ("cases", 0, field, 0)


def test_range_checks_one_graph_at_a_time_and_keeps_owner_position():
    net = network(("A", "T", "I"), ((0, 1, 2**59),))
    flow = ng.Flow((0, 2), (1,))
    single = CapacityQuery((flow,), mesh())
    request = replace(single, pairs=(flow,) * 6)
    p = ng_prepare(net, queries=(request,), units=UNIT)
    assert p.units_report.augmented_capacity_sum_units == 3 * 2**59 + 2
    assert p.units_report.augmented_cost_sum == 4
    result = request.run(p, outputs=ng.Outputs(edge_flows=True))
    control = single.run(p, outputs=ng.Outputs(edge_flows=True))
    assert result.delivered.tolist() == [[2**59] * 6]
    assert control.delivered.tolist() == [[2**59]]
    for i in range(6):
        assert (
            result.outputs.edge_flows.links[0, i].tolist()
            == control.outputs.edge_flows.links[0, 0].tolist()
        )
        owned = [j for j, edge in enumerate(result.ingress) if edge.owner == i]
        assert [result.ingress[j].source for j in owned] == [0, 2]
        assert (
            result.outputs.edge_flows.ingress[0, i, owned].tolist()
            == control.outputs.edge_flows.ingress[0, 0].tolist()
        )


def test_lossy_ingress_exclusive_range_at_public_and_internal_edges():
    net = network(("A", "T", "I"), ((0, 1, 1),))
    flow = ng.Flow((0, 2), (1,))
    query = CapacityQuery((flow,), mesh(lossy=True), offer=2**61 - 2, design_demand=1)
    p = ng_prepare(net, queries=(query,), units=UNIT)
    assert p.units_report.augmented_capacity_sum_units == 2**62 - 2
    assert query.run(p).delivered[0, 0] == 1
    with pytest.raises(ng.UnitRangeError) as err:
        replace(query, offer=2**61 - 1).run(p)
    assert (err.value.path, err.value.q, err.value.units) == (
        ("query", "offer"),
        1,
        2**62,
    )
    assert query.run(p).delivered[0, 0] == 1

    singleton = replace(query, pairs=(ng.Flow((0,), (1,)),), offer=2**62 - 3)
    result = singleton.run(p)
    assert not result.ingress and result.delivered.tolist() == [[1]]
    one = topology._Ingress(0, (0,), 2**62 - 3)
    graph = p._graph_for((one,), ("query", "offer"), one.offer).graph
    assert sum(map(int, graph.edge_capacity_units())) == 2**62 - 1
    with pytest.raises(ng.UnitRangeError) as err:
        p._graph_for((replace(one, offer=2**62 - 2),), ("query", "offer"))
    assert err.value.units == 2**62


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


def test_exact_report_and_retired_topology_names():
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
    with pytest.raises(AttributeError, match="has no attribute 'topology'"):
        _ = p.topology
    with pytest.raises(AttributeError, match="ResolvedDemand"):
        _ = ng.ResolvedDemand
    for module, name in (
        (ng, "PreparedTopology"),
        (topology, "PreparedTopology"),
        (topology, "compile_topology"),
    ):
        with pytest.raises(AttributeError, match=f"has no attribute '{name}'"):
            getattr(module, name)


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
