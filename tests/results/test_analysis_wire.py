"""Independent amount/label oracles and closed wire validation for native analyses."""

from dataclasses import fields

import ngraph as t3api
from ngraph import Flow, Outputs
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.controller.helpers import labels
from tests.forwarding_inputs import OPTIMIZED
from tests.prepared import direction_name, prepare

PAIR = (Flow((0,), (2,)),)


def graph():
    return Network(("a", "b", "t"), (0, 0, 1), (1, 2, 2), (2, 3, 2), (1, 5, 2))


def prepared(volumes=(4, 3)):
    demands = tuple(
        Demand(
            f"load|{i}",
            v,
            Flow((0,), (2,)),
            forwarding=t3api.ForwardingModel(t3api.CentralizedTE("optimized")),
        )
        for i, v in enumerate(volumes)
    )
    return prepare(graph(), demands={"load": demands}, units=UnitsSettings(1))


def edge(link, direction="forward"):
    return {"link": link, "direction": direction}


def edge_value(prepared, edge_id):
    ref = prepared._topology.edge_refs[edge_id]
    return edge(
        labels(prepared.network)[ref.link], direction_name(prepared.network, ref)
    )


def test_capacity_all_amounts_arrays_cuts_and_requested_curve():
    context = prepared()
    analysis = CapacityQuery(PAIR, OPTIMIZED).run(
        context,
        workers=1,
        outputs=Outputs(
            edge_flows=True,
            residual=True,
            edge_reservations=True,
            saturated_boundary_edges=True,
            min_cut=True,
            by_source=True,
            cost=True,
            cost_distribution=True,
            by_tunnel=True,
            plan=True,
            calls=True,
            drops_by_edge=True,
        ),
    )
    out = analysis.outputs
    assert analysis.rows == PAIR and not analysis.ingress
    assert analysis.admission == ("controlled",)
    assert analysis.requested.tolist() == [[-1]]
    assert analysis.admitted.tolist() == analysis.delivered.tolist() == [[5]]
    assert analysis.source_drops.tolist() == analysis.edge_drops.tolist() == [[0]]
    assert analysis.termination.tolist() == [[t3api.Termination.EXHAUSTED]]
    assert out.calls.delivered.tolist() == out.calls.delivery_delta.tolist() == [[5]]
    assert out.calls.undelivered.tolist() == [[-1]]
    assert out.calls.source_drops.tolist() == [[0]]
    assert out.calls.edge_drops[0, 0] == out.drops_by_edge[0, 0] == ()
    assert out.by_source[0, 0] == (t3api.SourceFlow(0, None, 5, 5, 0, 0),)
    assert out.by_tunnel[0, 0] == (
        t3api.TunnelFlow(0, 0, "up", 2, 2, 0),
        t3api.TunnelFlow(1, 0, "up", 3, 3, 0),
    )
    assert out.plan[0, 0] == t3api.Unavailable("inapplicable")
    assert out.cost[0, 0] == 21
    assert out.edge_flows.links[0, 0].tolist() == [[2, 0], [3, 0], [2, 0]]
    assert out.residual.links[0, 0].tolist() == [[0, 2], [0, 3], [0, 2]]
    assert out.edge_reservations.links[0, 0].tolist() == [[0, 0]] * 3
    assert (
        out.min_cut[0, 0]
        == out.saturated_boundary_edges[0, 0]
        == (
            t3api.DirectedLink(0, 0),
            t3api.DirectedLink(1, 0),
        )
    )
    report = out.cost_distribution[0, 0]
    assert report.kind == "marginal_curve"
    assert report.cost_domain == "physical_network"
    assert [(b.marginal_cost, b.units) for b in report.bins] == [(3, 2), (5, 3)]


def test_default_outputs_are_absent_finite_zero_is_not_unlimited():
    result = CapacityQuery(PAIR, OPTIMIZED, offer=0).run(prepared(), workers=1)
    assert (
        result.requested.tolist()
        == result.admitted.tolist()
        == result.delivered.tolist()
        == [[0]]
    )
    assert result.termination.tolist() == [[t3api.Termination.COMPLETE]]
    assert all(
        getattr(result.outputs, field.name) is None for field in fields(result.outputs)
    )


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
    result = CapacityQuery((Flow((0,), (1,)),), OPTIMIZED).run(
        context, workers=1, outputs=Outputs(cost=True)
    )
    assert type(result.outputs.cost[0, 0]) is int and result.outputs.cost[0, 0] == 2**70
