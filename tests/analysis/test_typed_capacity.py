"""Capacity uses case and pair axes and keeps the selected offer semantics."""

from fractions import Fraction

import pytest

import ngraph as ng
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.prepared import prepare as ng_prepare


@pytest.mark.parametrize("routing", (ng.DistributedTE(), ng.CentralizedTE("equal")))
def test_uncontrolled_mesh_uses_design_as_offer(routing):
    network = Network(("S", "T"), (0,), (1,), (2,), (1,))
    query = CapacityQuery(
        (ng.Flow((0,), (1,)),),
        ng.Mesh("m", 1, routing, admission="none"),
        design_demand=2,
    )
    prepared = ng_prepare(network, queries=(query,), units=UnitsSettings(1))
    result = query.run(prepared, workers=1)
    assert result.requested.tolist() == result.delivered.tolist() == [[2]]
    assert result.admission == ("none",)


def two_links(*, capacity=(2, 10), repair=False, switch=False):
    return ng_prepare(
        Network(
            ("A", "B"),
            (0, 0),
            (1, 1),
            capacity,
            (1, 1),
            node_local_repair=(repair, False),
            node_switchover=(switch, False),
        ),
        units=UnitsSettings(1),
    )


def test_arrays_and_independent_cases():
    prep = two_links()
    pairs = (ng.Flow((0,), (0,)), ng.Flow((0,), (1,)))
    query = CapacityQuery(pairs, ng.ForwardingModel(ng.CentralizedTE("optimized")))
    cases = (ng.Case(), ng.Case(links=(1,)))
    result = query.run(prep, cases=cases, outputs=ng.Outputs(min_cut=True))
    assert isinstance(result, ng.CapacityAnalysis)
    assert result.cases == cases
    assert result.rows == pairs
    assert result.delivered.tolist() == [[0, 12], [0, 2]]
    assert result.requested.tolist() == [[0, -1], [0, -1]]
    assert result.termination[:, 0].tolist() == [ng.Termination.NOT_RUN] * 2
    assert result.outputs.min_cut[0, 0] == ng.Unavailable("inapplicable")
    assert result.outputs.min_cut[0, 1] == (
        ng.DirectedLink(0, 0),
        ng.DirectedLink(1, 0),
    )
    assert not result.delivered.flags.writeable
    assert query.run(prep, cases=()).delivered.shape == (0, 2)
    with pytest.raises(ng.InputError) as found:
        query.run(prep, outputs=ng.Outputs(loads=True))
    assert found.value.path == ("outputs", "loads")
    with pytest.raises(TypeError, match="forwarding"):
        CapacityQuery(pairs)


def test_mesh_design_controls_bound_and_installed_layout():
    prep = two_links()
    pairs = (ng.Flow((0,), (1,)),)
    routing = ng.CentralizedTE("optimized", prefer_headroom=True)
    mesh = ng.Mesh("m", 256, routing, up_to=True)
    assert CapacityQuery(pairs, mesh).run(prep).delivered.tolist() == [[12]]
    assert CapacityQuery(pairs, mesh, design_demand=0).run(prep).delivered.tolist() == [
        [10]
    ]
    query = CapacityQuery(
        pairs,
        ng.Mesh("m", 256, routing, up_to=True, admission="none"),
        design_demand=12,
        offer=2,
    )
    source = query.run(prep, outputs=ng.Outputs(forwarding=True))
    (installed,) = source.outputs.forwarding
    assert len(installed.programs[0].tunnels) == 6


def test_fractional_design_demand_sizes_the_distributed_tunnel_up():
    network = Network(("S", "B", "T"), (0, 1, 0), (1, 2, 2), (2, 2, 10), (1, 1, 5))
    prepared = ng_prepare(network, units=UnitsSettings(1))
    query = CapacityQuery(
        (ng.Flow((0,), (2,)),),
        ng.Mesh("m", 1, ng.DistributedTE()),
        offer=Fraction(5, 2),
        design_demand=Fraction(5, 2),
    )
    result = query.run(prepared, workers=1, outputs=ng.Outputs(edge_flows=True))
    # Three units cannot use the cheaper two-unit path S–B–T.
    assert result.requested.tolist() == result.delivered.tolist() == [[3]]
    assert result.outputs.edge_flows.links[0, 0].tolist() == [[0, 0], [0, 0], [3, 0]]


def test_fractional_pooled_offer_reaches_the_augmented_capacity_limit():
    network = Network(("S0", "S1", "T"), (0, 1), (2, 2), (4, 4), (1, 1))
    prepared = ng_prepare(network, units=UnitsSettings(1))
    mesh = ng.Mesh("m", 1, ng.CentralizedTE("optimized"), admission="none")
    pairs = (ng.Flow((0, 1), (2,)),)
    limit = 2**62
    # Four physical directions of four units and two ingresses of the rounded
    # offer hit the bound at 16 + 2 * (2**61 - 8).
    ingress = (limit - 16) // 2
    legal = CapacityQuery(pairs, mesh, offer=ingress - 1).run(prepared, workers=1)
    assert legal.requested.tolist() == [[ingress - 1]]
    assert legal.delivered.tolist() == [[4]]
    offer = ingress - Fraction(3, 4)
    with pytest.raises(ng.UnitRangeError, match="augmented capacity sum") as refused:
        CapacityQuery(pairs, mesh, offer=offer).run(prepared, workers=1)
    assert refused.value.path == ("query", "offer")
    assert (refused.value.value, refused.value.units, refused.value.q) == (
        offer,
        limit,
        1,
    )


def test_combined_mesh_keeps_separate_tail_sets_and_ingress_owners():
    network = Network(
        ("S0", "S1", "T", "U"),
        (0, 0),
        (2, 3),
        (2, 4),
        (1, 1),
        node_switchover=(False, False, False, False),
    )
    pair = ng.Flow((0, 1), (2, 3))
    query = CapacityQuery(
        (pair, pair),
        ng.Mesh("m", 1, ng.CentralizedTE("optimized")),
    )
    prepared = ng_prepare(network, queries=(query,), units=UnitsSettings(1))
    flags = ng.Outputs(forwarding=True, edge_flows=True, plan=True)
    result = query.run(prepared, outputs=flags, workers=1)
    assert result.delivered.tolist() == [[6, 6]]
    assert result.termination.tolist() == [[ng.Termination.EXHAUSTED] * 2]
    assert {(edge.owner, edge.source, edge.tail) for edge in result.ingress} == {
        (owner, source, tail)
        for owner in (0, 1)
        for source in (0, 1)
        for tail in (2, 3)
    }
    assert result.outputs.edge_flows.links[0, :, :, 0].tolist() == [[2, 4], [2, 4]]
    # Each row has an ingress at S0 for each tail, not one overwritten value.
    carried = result.outputs.edge_flows.ingress[0, 0]
    assert {
        edge.tail: units
        for edge, units in zip(result.ingress, carried, strict=False)
        if edge.owner == 0 and edge.source == 0 and units
    } == {2: 2, 3: 4}
    (installed,) = result.outputs.forwarding
    assert {tunnel.destination for tunnel in installed.programs[0].tunnels} == {2, 3}


def test_distributed_mesh_missing_design_and_uncontrolled_missing_offer():
    prep = two_links()
    pair = (ng.Flow((0,), (1,)),)
    with pytest.raises(ng.InputError) as found:
        CapacityQuery(pair, ng.Mesh("m", 1, ng.DistributedTE())).run(prep)
    assert found.value.path == ("query", "design_demand")
    mesh = ng.Mesh("m", 1, ng.CentralizedTE("equal"), admission="none")
    with pytest.raises(ng.InputError) as found:
        CapacityQuery(pair, mesh).run(prep)
    assert found.value.path == ("query", "offer")


def test_calculation_failure_does_not_install_a_forwarding():
    net = Network(
        ("n0", "n1", "n2", "n3", "n4", "n5"),
        (0, 1, 1, 2, 3, 3, 4, 4),
        (1, 2, 5, 3, 0, 5, 0, 2),
        (1, 1000, 1000, 2, 1000, 1000, 1000, 1000),
        (1,) * 8,
    )
    forwarding = ng.ForwardingModel(
        ng.PinnedRoutes(("one", "two")),
        admission="none",
        routes={
            "one": ng.RouteSpec(nodes=(4, 0, 1, 2, 3, 5), weight=1),
            "two": ng.RouteSpec(nodes=(4, 2, 3, 0, 1, 5), weight=2),
        },
    )
    prep = ng_prepare(net, units=UnitsSettings(1))
    query = CapacityQuery((ng.Flow((4,), (5,)),), forwarding, offer=3)
    result = query.run(prep, outputs=ng.Outputs(forwarding=True, by_source=True))
    assert result.failed.tolist() == [True]
    assert result.failures[0].kind == "loss_iteration"
    assert result.outputs.forwarding == (ng.Unavailable("failed"),)
    assert result.outputs.by_source[0, 0] == ng.Unavailable("failed")
    assert result.termination.tolist() == [[ng.Termination.NOT_RUN]]
    assert result.delivered.tolist() == [[0]]


def test_metric_case_keeps_its_physical_link_coordinates():
    prep = ng_prepare(
        Network(
            ("S", "A", "B", "T"),
            (0, 0, 1, 2),
            (1, 2, 3, 3),
            (10, 4, 10, 10),
            (1, 1, 1, 1),
        ),
        units=UnitsSettings(1),
    )
    result = CapacityQuery(
        (ng.Flow((0,), (3,)),), ng.ForwardingModel(ng.ShortestPaths())
    ).run(
        prep,
        cases=(ng.Case(metrics={ng.DirectedLink(0, 0): 5}),),
        outputs=ng.Outputs(edge_flows=True),
    )
    assert result.delivered.tolist() == [[4]]
    assert result.outputs.edge_flows.links[0, 0].tolist() == [
        [0, 0],
        [4, 0],
        [0, 0],
        [4, 0],
    ]


def test_pooled_combined_capacity_uses_the_same_sets_as_placement():
    network = Network(
        ("S0", "S1", "T", "U"), (0, 1, 0, 1), (2, 3, 3, 2), (2, 4, 3, 5), (1, 1, 1, 1)
    )
    mesh = ng.Mesh("m", 1, ng.CentralizedTE("optimized"))
    pair = ng.Flow((0, 1), (2, 3))
    prep = ng_prepare(
        network,
        units=UnitsSettings(1),
        demands={"d": (Demand("both", 30, pair, mesh),)},
    )
    assert PlacementQuery("d").run(prep).delivered.tolist() == [[9]]
    for offer in (None, 30):
        result = CapacityQuery((pair,), mesh, offer=offer).run(prep)
        assert result.delivered.tolist() == [[9]]
        assert result.termination.tolist() == [[ng.Termination.EXHAUSTED]]


def test_fractional_minimum_must_fit_the_available_path():
    network = Network(("S", "B", "T"), (0, 1, 0), (1, 2, 2), (2, 2, 10), (1, 1, 5))
    p = ng_prepare(network, units=UnitsSettings(1))
    for minimum, expected in (
        (2, [[2, 0], [2, 0], [0, 0]]),
        (Fraction(21, 10), [[0, 0], [0, 0], [2, 0]]),
    ):
        query = CapacityQuery(
            (ng.Flow((0,), (2,)),),
            ng.Mesh("m", 1, ng.DistributedTE(min_unreserved_bandwidth=minimum)),
            offer=2,
            design_demand=2,
        )
        result = query.run(p, workers=1, outputs=ng.Outputs(edge_flows=True))
        assert result.requested.tolist() == result.delivered.tolist() == [[2]]
        assert result.outputs.edge_flows.links[0, 0].tolist() == expected
