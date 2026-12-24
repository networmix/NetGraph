"""Independent amount/label oracles and closed wire validation for native analyses."""

import ngraph as t3api
from ngraph import Flow, Outputs
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import OPTIMIZED
from tests.prepared import MaxFlow, prepare

PAIR = (Flow((0,), (2,)),)


def graph():
    return Network(("a", "b", "t"), (0, 0, 1), (1, 2, 2), (2, 3, 2), (1, 5, 2))


def prepared(volumes=(4, 3)):
    demands = tuple(
        Demand(f"load|{i}", v, Flow((0,), (2,)), OPTIMIZED)
        for i, v in enumerate(volumes)
    )
    return prepare(graph(), demands={"load": demands}, units=UnitsSettings(1))


def test_capacity_all_amounts_arrays_cuts_and_requested_curve():
    analysis = MaxFlow(PAIR).run(
        prepared(),
        outputs=Outputs(
            edge_flows=True,
            residual=True,
            edge_reservations=True,
            saturated_boundary_edges=True,
            min_cut=True,
            by_source=True,
            cost_distribution=True,
            by_tunnel=True,
        ),
    )
    ((row,),) = analysis.rows
    flow = row.result
    assert (flow.admitted, flow.delivered) == (5, 5)
    assert (flow.source_drops, flow.edge_drops) == (0, [])
    assert [(s.source, s.admitted, s.delivered) for s in flow.by_source] == [(0, 5, 5)]
    assert [(t.entry_id, t.assigned, t.delivered) for t in flow.by_tunnel] == [
        (0, 2, 2),
        (1, 3, 3),
    ]
    assert row.total_cost == 21
    assert analysis.links("edge_flows")[0, 0].tolist() == [[2, 0], [3, 0], [2, 0]]
    assert analysis.links("residual")[0, 0].tolist() == [[0, 2], [0, 3], [0, 2]]
    assert analysis.links("edge_reservations")[0, 0].tolist() == [[0, 0]] * 3
    assert (
        analysis.edges("min_cut")[0, 0]
        == analysis.edges("saturated_boundary")[0, 0]
        == (t3api.DirectedLink(0, 0), t3api.DirectedLink(1, 0))
    )
    report = analysis.cost_distribution()
    assert report.kind == "marginal_curve"
    assert report.cost_domain == "physical_network"
    assert [(b.marginal_cost, b.units) for b in report.bins] == [(3, 2), (5, 3)]


def test_placement_exact_totals():
    context = prepared()
    placed = PlacementQuery("load").run(context, workers=1, outputs=Outputs(cost=True))
    # A three-unit direct link and a two-unit detour bound the sum by five.
    # The first five Webster turns are large, small, large, small, large.
    assert placed.reference.tolist() == [4, 3]
    assert placed.requested.tolist() == [[4, 3]]
    assert placed.delivered.tolist() == [[3, 2]]
    assert placed.admitted.tolist() == [[3, 2]]
    assert placed.source_drops.tolist() == placed.edge_drops.tolist() == [[0, 0]]
    # The first two turns each use the cost-3 detour once. The last three use the cost-5 direct link.
    assert placed.outputs.cost.tolist() == [[13, 8]]


def test_big_integer_totals_and_costs_never_round_through_float():
    context = prepared((*(2**61 for _ in range(9)), 3))
    result = PlacementQuery("load").run(context, workers=1)
    reference = tuple(map(int, result.reference))
    admitted = tuple(map(int, result.admitted[0]))
    assert sum(reference) == 9 * 2**61 + 3 > 2**64
    assert (
        sum(ask - placed for ask, placed in zip(reference, admitted, strict=True))
        == 9 * 2**61 - 2
    )
    network = Network(("s", "t"), (0,), (1,), (2**40,), (2**30,))
    context = prepare(network, units=UnitsSettings(1))
    result = MaxFlow((Flow((0,), (1,)),)).run(context)
    assert type(result.cost[0, 0]) is int and result.cost[0, 0] == 2**70
