"""Admission, mesh sharing, and absorbing tails under drain preferences."""

from dataclasses import replace

import pytest

import ngraph as ng
from ngraph.analysis.capacity import CapacityQuery, _run_capacity
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.prepared import prepare as ng_prepare

_TE_MODELS = (
    ng.ForwardingModel(ng.CentralizedTE("optimized")),
    ng.Mesh("m", 1, ng.CentralizedTE("optimized")),
    ng.Mesh("m", 1, ng.DistributedTE()),
    ng.Mesh("m", 1, ng.DistributedTE(), admission="none"),
)


@pytest.mark.parametrize("model", _TE_MODELS[1:])
def test_mesh_uses_the_cheapest_clear_tail_first(model):
    # B and C both have room for the whole offer. M is as cheap as B,
    # but delivery there is marked. Between the two clear tails, B is cheaper.
    net = Network(("S", "B", "C", "M"), (0, 0, 0), (1, 2, 3), (10, 10, 10), (1, 5, 1))
    flow = ng.Flow((0,), (1, 2, 3))
    prep = ng_prepare(
        net, demands={"d": (Demand("d", 8, flow, model),)}, units=UnitsSettings(1)
    )
    case = ng.Case(last_resort=ng.Elements(nodes=(3,)))
    placed = PlacementQuery("d").run(
        prep,
        cases=(case,),
        outputs=ng.Outputs(loads=True, cost_distribution=True),
        workers=1,
    )
    measured = CapacityQuery((flow,), model, offer=8, design_demand=8).run(
        prep,
        cases=(case,),
        outputs=ng.Outputs(edge_flows=True, cost_distribution=True),
        workers=1,
    )
    assert placed.delivered.tolist() == measured.delivered.tolist() == [[8]]
    expected = [[8, 0], [0, 0], [0, 0]]
    assert (
        placed.outputs.loads[0].tolist()
        == measured.outputs.edge_flows.links[0, 0].tolist()
        == expected
    )
    for analysis in (placed, measured):
        assert [
            (item.physical_path_cost, item.delivered_units)
            for item in analysis.outputs.cost_distribution[0, 0].bins
        ] == [(1, 8)]


@pytest.mark.parametrize("offer", [6, 8])
@pytest.mark.parametrize("model", _TE_MODELS)
@pytest.mark.parametrize("outgoing_marked", [False, True])
def test_te_marks_delivery_at_a_tail_but_not_transit(model, offer, outgoing_marked):
    net = Network(
        ("S", "M", "C", "D"), (0, 1, 0, 3), (1, 2, 3, 2), (10, 10, 4, 4), (1, 1, 5, 5)
    )
    flow = ng.Flow((0,), (1, 2))
    prep = ng_prepare(
        net,
        demands={"d": (Demand("d", offer, flow, model),)},
        units=UnitsSettings(1),
    )
    edges = (ng.DirectedLink(0, 1), ng.DirectedLink(1, 1)) if outgoing_marked else ()
    case = ng.Case(last_resort=ng.Elements(nodes=(1,), edges=edges))
    # An address-only mark leaves S→M→C clear. With M's directions marked,
    # only S→D→C is clear and it takes 4. The leftover takes the cheaper
    # single-mark route S→M rather than crossing M's marked direction to C.
    expected = [offer - 4, 0, 4, 4] if outgoing_marked else [offer, offer, 0, 0]
    placed = PlacementQuery("d").run(
        prep,
        cases=(case,),
        outputs=ng.Outputs(loads=True, forwarding=True),
        workers=1,
    )
    # A controlled counted set on entry prefers the only layout that can
    # carry the whole offer. The clear route to C can carry just 4.
    controlled_mesh = isinstance(model, ng.Mesh) and model.admission == "controlled"
    installed_loads = (
        [offer, 0, 0, 0] if outgoing_marked and controlled_mesh else expected
    )
    assert placed.delivered.tolist() == [[offer]]
    assert placed.outputs.loads[0, :, 0].tolist() == installed_loads
    (installed,) = placed.outputs.forwarding
    replay = installed._run(outputs=ng.Outputs(loads=True), workers=1)
    assert replay.delivered.tolist() == [[offer]]
    assert replay.outputs.loads[0, :, 0].tolist() == installed_loads
    measured = CapacityQuery(
        (flow,),
        model,
        offer=offer,
        design_demand=offer if isinstance(model, ng.Mesh) else None,
    ).run(
        prep,
        cases=(case,),
        outputs=ng.Outputs(edge_flows=True, forwarding=True),
        workers=1,
    )
    assert measured.delivered.tolist() == [[offer]]
    assert measured.outputs.edge_flows.links[0, 0, :, 0].tolist() == expected
    (installed_capacity,) = measured.outputs.forwarding
    if not controlled_mesh:
        if model is _TE_MODELS[0]:
            # Scalar capacity and controlled placement can number the same
            # installed paths in different orders. IDs belong to each program.
            def forwarding(program):
                return {
                    replace(tunnel, entry_id=0, local_index=0)
                    for tunnel in program.tunnels
                }

            (cap_program,) = installed_capacity.programs
            (placed_program,) = installed.programs
            assert cap_program.sources == placed_program.sources
            assert cap_program.destinations == placed_program.destinations
            assert cap_program.source_weights == placed_program.source_weights
            assert forwarding(cap_program) == forwarding(placed_program)
        else:
            assert installed_capacity.programs == installed.programs


def test_mesh_capacity_prefers_an_unmarked_tail_at_the_same_admission():
    net = Network(("A", "B", "C"), (0, 0), (1, 2), (10, 10), (1, 2))
    flow = ng.Flow((0,), (1, 2))
    mesh = ng.Mesh("m", 1, ng.CentralizedTE("optimized"), admission="none")
    p = ng_prepare(net, units=UnitsSettings(1))
    analysis = CapacityQuery((flow,), mesh, offer=8, design_demand=8).run(
        p,
        cases=(ng.Case(), ng.Case(last_resort=ng.Elements(nodes=(1,)))),
        outputs=ng.Outputs(edge_flows=True, plan=True),
        workers=1,
    )
    assert analysis.delivered.tolist() == [[8], [8]]
    assert analysis.outputs.edge_flows.links[:, 0, :, 0].tolist() == [[8, 0], [0, 8]]
    # One LSP to each tail is laid in both cases; only the load moves.
    assert [plan.total_tunnel_cost for plan in analysis.outputs.plan[:, 0]] == [3, 3]


def test_te_delivery_attachment_does_not_change_physical_readings():
    # B is still a usable transit router when its address alone is marked.
    # The metric variant reorders S's edge IDs and the capacity variant
    # clips B→C to 6. The physical cut is B→C, not an attachment.
    net = Network(("S", "B", "C", "X"), (0, 0, 1), (3, 1, 2), (10, 10, 10), (1, 2, 3))
    flow = ng.Flow((0,), (1, 2))
    model = ng.ForwardingModel(ng.CentralizedTE("optimized"))
    prep = ng_prepare(
        net, demands={"d": (Demand("d", 9, flow, model),)}, units=UnitsSettings(1)
    )
    case = ng.Case(
        capacities={ng.DirectedLink(2, 1): 6},
        metrics={ng.DirectedLink(0, 0): 9},
        last_resort=ng.Elements(nodes=(1,)),
    )
    opts = ng.Outputs(
        edge_flows=True,
        cost=True,
        cost_distribution=True,
        forwarding=True,
        saturated_boundary_edges=True,
        residual=True,
    )
    delivery = ng.Case(capacities={ng.DirectedLink(2, 1): 6})
    for query in (
        PlacementQuery("d"),
        CapacityQuery((flow,), model, offer=9),
    ):
        result = query.run(prep, cases=(case,), outputs=opts, workers=1)
        assert result.delivered.tolist() == [[9]]
        assert result.outputs.edge_flows.links[0, 0, :, 0].tolist() == [0, 9, 6]
        assert result.outputs.edge_flows.ingress is None
        assert result.outputs.residual.links[0, 0, :, 0].tolist() == [10, 1, 0]
        assert result.outputs.saturated_boundary_edges[0, 0] == (ng.DirectedLink(2, 1),)
        assert result.outputs.cost[0, 0] == 6 * 5 + 3 * 2
        report = result.outputs.cost_distribution[0, 0]
        if isinstance(query, PlacementQuery):
            assert [
                (item.cost, item.physical_path_cost, item.delivered_units)
                for item in report.bins
            ] == [(2, 2, 3), (5, 5, 6)]
        else:
            assert [(item.marginal_cost, item.units) for item in report.bins] == [
                (5, 6),
                (2, 3),
            ]
        (installed,) = result.outputs.forwarding
        (program,) = installed.programs
        assert program.destinations == (1, 2)
        assert {item.destination: item.path_cost for item in program.tunnels} == {
            1: 2,
            2: 5,
        }
        if isinstance(query, CapacityQuery):
            replay = _run_capacity(
                prep, query, (case,), ng.Outputs(cost=True), 1, deliveries=(delivery,)
            )
        else:
            replay = installed._run(
                cases=(delivery,), outputs=ng.Outputs(cost=True), workers=1
            )
        assert replay.delivered.tolist() == [[9]]
        assert replay.outputs.cost[0, 0] == 36


@pytest.mark.parametrize(
    "forwarding",
    [
        ng.ForwardingModel(ng.CentralizedTE("optimized")),
        ng.Mesh("m", 1, ng.DistributedTE()),
    ],
)
def test_marked_tail_uses_fixed_setup_or_free_rearrangement(forwarding):
    # B needs S→A; C can take S→D→E instead. The zero reverse E→A
    # means C's booking on S→A would otherwise prevent any B delivery.
    net = Network(
        ("S", "A", "D", "E", "C", "B"),
        (0, 1, 3, 0, 2, 1),
        (1, 3, 4, 2, 3, 5),
        (10,) * 6,
        (1, 1, 1, 5, 5, 1),
    )
    flow = ng.Flow((0,), (4, 5))
    demand = Demand("d", 20, flow, forwarding)
    prep = ng_prepare(net, demands={"d": (demand,)}, units=UnitsSettings(1))
    no_return = {ng.DirectedLink(1, 3): 0}
    cases = (
        ng.Case(capacities=no_return),
        ng.Case(capacities=no_return, last_resort=ng.Elements(nodes=(5,))),
    )
    expected = [[10, 0], [0, 0], [10, 0], [10, 0], [10, 0], [10, 0]]
    placed = PlacementQuery("d").run(
        prep,
        cases=cases,
        outputs=ng.Outputs(loads=True),
        workers=1,
    )
    if isinstance(forwarding, ng.Mesh):
        # Both full-width templates miss. Each local fallback can plan ten
        # along S–A, so they share that link. The mark changes the chosen tail.
        assert placed.delivered.tolist() == [[10], [10]]
        assert placed.outputs.loads[:, :, 0].tolist() == [
            [10, 0, 0, 0, 0, 10],
            [10, 10, 10, 0, 0, 0],
        ]
    else:
        assert placed.delivered.tolist() == [[20], [20]]
        assert placed.outputs.loads.tolist() == [expected] * 2
    measured = CapacityQuery(
        (flow,),
        forwarding,
        offer=20,
        design_demand=20 if isinstance(forwarding, ng.Mesh) else None,
    ).run(prep, cases=cases, outputs=ng.Outputs(edge_flows=True), workers=1)
    assert measured.delivered.tolist() == [[20], [20]]
    assert measured.outputs.edge_flows.links[:, 0].tolist() == [expected] * 2


@pytest.mark.parametrize(
    "admission, routing, expected",
    [
        ("controlled", ng.DistributedTE(), [5, 5]),
        ("controlled", ng.CentralizedTE("optimized"), [5, 5]),
        ("none", ng.DistributedTE(), [10, 0]),
        ("none", ng.CentralizedTE("optimized"), [5, 5]),
    ],
)
def test_address_marks_do_not_move_a_mesh_claim_to_another_priority(
    admission, expected, routing
):
    net = Network(
        ("S", "X", "T1", "T2", "T3"),
        (0, 1, 1, 1),
        (1, 2, 3, 4),
        (10,) * 4,
        (1,) * 4,
    )
    mesh = ng.Mesh("m", 1, routing, admission=admission)
    demands = (
        Demand("d1", 10, ng.Flow((0,), (2,)), mesh),
        Demand("d2", 10, ng.Flow((0,), (3, 4)), mesh),
    )
    prep = ng_prepare(net, demands={"d": demands}, units=UnitsSettings(1))
    cases = (
        ng.Case(),
        ng.Case(last_resort=ng.Elements(nodes=(2,))),
        ng.Case(last_resort=ng.Elements(nodes=(4,))),
        ng.Case(last_resort=ng.Elements(nodes=(2, 4))),
    )
    placed = PlacementQuery("d").run(
        prep,
        cases=cases,
        outputs=ng.Outputs(loads=True),
        workers=1,
    )
    assert placed.delivered.tolist() == [expected] * 4
    assert placed.outputs.loads[3, :, 0].tolist() == [10, *expected, 0]


@pytest.mark.parametrize("routing", [ng.DistributedTE(), ng.CentralizedTE("optimized")])
def test_marks_outside_candidate_paths_do_not_reorder_mesh_tails(routing):
    # B is cheaper but has less room. A source address or a direction pointing
    # back at the source adds no preference to either candidate path.
    net = Network(("S", "B", "C"), (0, 0), (1, 2), (8, 10), (1, 2))
    flow = ng.Flow((0,), (1, 2))
    demand = Demand("d", 8, flow, ng.Mesh("m", 1, routing))
    prep = ng_prepare(net, demands={"d": (demand,)}, units=UnitsSettings(1))
    cases = (
        ng.Case(),
        ng.Case(last_resort=ng.Elements(nodes=(0,))),
        ng.Case(last_resort=ng.Elements(edges=(ng.DirectedLink(0, 1),))),
    )
    result = PlacementQuery("d").run(
        prep, cases=cases, outputs=ng.Outputs(loads=True), workers=1
    )
    assert result.delivered.tolist() == [[8]] * 3
    assert result.outputs.loads.tolist() == [[[8, 0], [0, 0]]] * 3


@pytest.mark.parametrize("allocation", ["equal", "weighted"])
def test_search_for_a_clear_tail_cannot_walk_through_another_tail(allocation):
    # S→M→C is not a route to C for this pool, because arrival at M ends it.
    # M has a marked address, so the clear route must use S→D→C.
    net = Network(
        ("S", "M", "C", "D"),
        (0, 1, 0, 3),
        (1, 2, 3, 2),
        (10,) * 4,
        (1, 1, 5, 5),
    )
    forwarding = ng.ForwardingModel(ng.ShortestPaths(allocation=allocation))
    demand = Demand("d", 8, ng.Flow((0,), (1, 2)), forwarding)
    prep = ng_prepare(net, demands={"d": (demand,)}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(
        prep,
        cases=(ng.Case(last_resort=ng.Elements(nodes=(1,))),),
        outputs=ng.Outputs(loads=True),
        workers=1,
    )
    assert result.delivered.tolist() == [[8]]
    assert result.outputs.loads.tolist() == [[[0, 0], [0, 0], [8, 0], [8, 0]]]
