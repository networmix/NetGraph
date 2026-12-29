"""Admission, mesh sharing, and absorbing tails under drain preferences."""

from dataclasses import replace
from itertools import pairwise

import pytest

import ngraph as ng
from ngraph.analysis.capacity import CapacityQuery, max_flows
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
    assert placed.delivered.tolist() == [[8]]
    assert placed.outputs.loads[0].tolist() == [[8, 0], [0, 0], [0, 0]]
    assert [
        (item.physical_path_cost, item.delivered_units)
        for item in placed.outputs.cost_distribution[0, 0].bins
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
    # A controlled set of reserving LSPs prefers the only layout that can carry the
    # whole offer. The clear route to C can carry just 4.
    whole = isinstance(model.routing, ng.DistributedTE) and (
        model.admission == "controlled"
    )
    installed_loads = [offer, 0, 0, 0] if outgoing_marked and whole else expected
    assert placed.delivered.tolist() == [[offer]]
    assert placed.outputs.loads[0, :, 0].tolist() == installed_loads
    (installed,) = placed.outputs.forwarding
    replay = installed._run(outputs=ng.Outputs(loads=True), workers=1)
    assert replay.delivered.tolist() == [[offer]]
    assert replay.outputs.loads[0, :, 0].tolist() == installed_loads


def test_mesh_prefers_an_unmarked_tail_at_the_same_admission():
    net = Network(("A", "B", "C"), (0, 0), (1, 2), (10, 10), (1, 2))
    flow = ng.Flow((0,), (1, 2))
    mesh = ng.Mesh("m", 1, ng.CentralizedTE("optimized"), admission="none")
    demand = Demand("d", 8, flow, mesh)
    p = ng_prepare(net, demands={"d": (demand,)}, units=UnitsSettings(1))
    analysis = PlacementQuery("d").run(
        p,
        cases=(ng.Case(), ng.Case(last_resort=ng.Elements(nodes=(1,)))),
        outputs=ng.Outputs(edge_flows=True),
        workers=1,
    )
    assert analysis.delivered.tolist() == [[8], [8]]
    assert analysis.outputs.edge_flows.links[:, 0, :, 0].tolist() == [[8, 0], [0, 8]]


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
    result = PlacementQuery("d").run(prep, cases=(case,), outputs=opts, workers=1)
    assert result.delivered.tolist() == [[9]]
    assert result.outputs.edge_flows.links[0, 0, :, 0].tolist() == [0, 9, 6]
    assert result.outputs.edge_flows.ingress is None
    assert result.outputs.residual.links[0, 0, :, 0].tolist() == [10, 1, 0]
    assert result.outputs.saturated_boundary_edges[0, 0] == (ng.DirectedLink(2, 1),)
    assert result.outputs.cost[0, 0] == 6 * 5 + 3 * 2
    assert [
        (item.cost, item.physical_path_cost, item.delivered_units)
        for item in result.outputs.cost_distribution[0, 0].bins
    ] == [(2, 2, 3), (5, 5, 6)]
    (installed,) = result.outputs.forwarding
    (program,) = installed.programs
    assert program.destinations == (1, 2)
    assert {item.destination: item.path_cost for item in program.tunnels} == {
        1: 2,
        2: 5,
    }
    replay = installed._run(cases=(delivery,), outputs=ng.Outputs(cost=True), workers=1)
    assert replay.delivered.tolist() == [[9]]
    assert replay.outputs.cost[0, 0] == 36

    # A maximum flow takes the free direction to B as well, at the same readings.
    flow_opts = replace(opts, cost=False, forwarding=False)
    for deliveries in ((), (delivery,)):
        (((row,), _),) = max_flows(
            prep, CapacityQuery((flow,)), (case,), flow_opts, 1, deliveries
        )
        carried = row.result.edge_flows[row.topology.link_edges]
        assert row.result.delivered == 10 and carried[:, 0].tolist() == [0, 10, 6]
        assert row.total_cost == 6 * 5 + 4 * 2
        assert row.result.edge_drops in ([], ())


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


def test_marked_directions_send_a_mesh_to_the_tail_with_a_clear_path():
    # Both paths to B cross a marked direction, and the path to C has room for 6.
    net = Network(("S", "B", "C"), (0, 0), (1, 2), (10, 6), (1, 2))
    mesh = ng.Mesh("m", 2, ng.CentralizedTE("optimized"), admission="none")
    demand = Demand("d", 8, ng.Flow((0,), (1, 2)), mesh)
    prep = ng_prepare(net, demands={"d": (demand,)}, units=UnitsSettings(1))
    marked = ng.Elements(edges=(ng.DirectedLink(0, 0),))
    result = PlacementQuery("d").run(
        prep,
        cases=(ng.Case(), ng.Case(last_resort=marked)),
        outputs=ng.Outputs(loads=True),
        workers=1,
    )
    assert result.delivered.tolist() == [[8], [8]]
    assert result.outputs.loads[:, :, 0].tolist() == [[8, 0], [2, 6]]


@pytest.mark.parametrize("admission", ["controlled", "none"])
@pytest.mark.parametrize(
    "marked",
    [
        ng.Elements(edges=(ng.DirectedLink(3, 0),)),
        ng.Elements(nodes=(3,)),
        ng.Elements(edges=tuple(ng.DirectedLink(link, 0) for link in range(4))),
        ng.Elements(nodes=(1, 2, 3)),
    ],
    ids=["unused link", "unused tail", "all links", "all tails"],
)
@pytest.mark.parametrize(
    ("rate", "expected"), [(50, [50, 0, 0, 0]), (51, [50, 0, 1, 0])]
)
def test_marks_that_decide_nothing_leave_the_cheapest_paths_first(
    marked, admission, rate, expected
):
    # A has a path of 50 at metric 1 and a detour at metric 1000. B has metric 2.
    net = Network(
        ("S", "A", "B", "C"),
        (0, 0, 0, 0),
        (1, 1, 2, 3),
        (50, 100, 100, 100),
        (1, 1000, 2, 9),
    )
    mesh = ng.Mesh("m", 2, ng.CentralizedTE("optimized"), admission=admission)
    demand = Demand("d", rate, ng.Flow((0,), (1, 2, 3)), mesh)
    prep = ng_prepare(net, demands={"d": (demand,)}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(
        prep,
        cases=(ng.Case(), ng.Case(last_resort=marked)),
        outputs=ng.Outputs(loads=True, plan=True),
        workers=1,
    )
    assert result.outputs.loads[:, :, 0].tolist() == [expected] * 2
    if admission == "controlled":
        # Admission can hide a wrong plan, so compare what each tail was planned for.
        healthy, drained = (
            {pair.destination: pair.bandwidth for pair in plans[0].pairs}
            for plans in result.outputs.plan
        )
        assert healthy == drained


@pytest.mark.parametrize("far", [(0, 2), (0, 3, 2)], ids=["one mark", "two marks"])
@pytest.mark.parametrize(
    ("lsps", "second", "to_a", "to_b"),
    [
        (1, 20, [0, 30], [20, 0, 0]),
        (1, 0, [0, 30], [20, 0, 0]),
        (2, 20, [10, 0], [20, 20, 0]),
    ],
    ids=["one LSP", "one LSP and one clear link", "two LSPs"],
)
def test_what_the_lsps_cannot_carry_around_marks_takes_the_cheapest_marked_path(
    far, lsps, second, to_a, to_b
):
    # A has a clear link of 10 and a marked one at metric 2. B has two clear links of 20
    # and a marked way at metric 90. One LSP to B can use only one of the clear links.
    ways = [(0, 1, 10, 1), (0, 1, 100, 2), (0, 2, 20, 1), (0, 2, second, 2)]
    ways += [(a, b, 100, 90 // (len(far) - 1)) for a, b in pairwise(far)]
    net = Network(("S", "A", "B", "X"), *map(tuple, zip(*ways, strict=True)))
    mesh = ng.Mesh("m", lsps, ng.CentralizedTE("optimized"), admission="none")
    demand = Demand("d", 50, ng.Flow((0,), (1, 2)), mesh)
    prep = ng_prepare(net, demands={"d": (demand,)}, units=UnitsSettings(1))
    marked = ng.Elements(
        edges=tuple(
            ng.DirectedLink(link, ways[link][0]) for link in (1, *range(4, len(ways)))
        )
    )
    result = PlacementQuery("d").run(
        prep,
        cases=(ng.Case(last_resort=marked),),
        outputs=ng.Outputs(loads=True),
        workers=1,
    )
    assert result.delivered.tolist() == [[50]]
    loads = result.outputs.loads[0, :, 0].tolist()
    assert loads == [*to_a, *to_b, *[0] * (len(ways) - 5)]


@pytest.mark.parametrize(
    "admission, routing, expected",
    [
        ("controlled", ng.DistributedTE(), [5, 5]),
        ("controlled", ng.CentralizedTE("optimized"), [5, 5]),
        ("none", ng.DistributedTE(), [10, 0]),
        ("none", ng.CentralizedTE("optimized"), [10, 0]),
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
    drained_tail = [expected] * 2
    if admission == "controlled" and isinstance(routing, ng.CentralizedTE):
        # T2 and T3 get equal shares and S-X is full, so d2 has no LSP. A demand with T2
        # as its only tail gets the same.
        assert placed.delivered.tolist() == [[10, 0]] * 2 + drained_tail
    else:
        assert placed.delivered.tolist() == [expected] * 2 + drained_tail
    first, second = expected
    # The first LSP of a controller takes all of S-X, so there is none to T2 for d2. The
    # one to the drained T3 is laid for no demand, and admission shares S-X with it.
    drained = admission == "controlled" and isinstance(routing, ng.CentralizedTE)
    tails = [first, 0, second] if drained else [first, second, 0]
    assert placed.outputs.loads[3, :, 0].tolist() == [10, *tails]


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
