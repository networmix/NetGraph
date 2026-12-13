"""Typed capacity questions, exact cuts and converged sensitivity."""

import netgraph_core as ngc
import pytest

import ngraph as t3api
from ngraph import Flow
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.units import UnitsSettings
from tests.controller.helpers import labels
from tests.forwarding_inputs import OPTIMIZED, declared
from tests.placement_fixture import network_of
from tests.prepared import direction_name, prepare


def _prepare(network):
    return prepare(network, units=UnitsSettings(1))


def _simple_network():
    return network_of(
        [("S", "A", 1, 1), ("A", "T", 1, 1), ("S", "B", 1, 1), ("B", "T", 1, 1)]
    )


def _pair(prepared, source, target):
    indices = prepared._topology.node_id_by_name
    return Flow((indices[source],), (indices[target],))


def _query(prepared, source="S", target="T", *, forwarding=OPTIMIZED, **kwargs):
    return CapacityQuery((_pair(prepared, source, target),), forwarding, **kwargs)


NO_OUTPUTS = t3api.Outputs()


def _capacity(prepared, *, outputs=NO_OUTPUTS, **options):
    return _query(prepared, **options).run(prepared, workers=1, outputs=outputs)


def test_capacity_combine_basic():
    prepared = _prepare(
        network_of([("A", "B", 2, 1), ("B", "C", 1, 1), ("A", "C", 1, 1)])
    )
    row = _capacity(
        prepared, source="A", target="C", outputs=t3api.Outputs(cost_distribution=True)
    )
    assert row.rows == (_pair(prepared, "A", "C"),)
    assert row.delivered[0, 0] == 2
    assert [
        (bin.marginal_cost, bin.units)
        for bin in row.outputs.cost_distribution[0, 0].bins
    ] == [
        (1, 1),
        (2, 1),
    ]


def test_capacity_pairwise_disjoint_groups():
    prepared = _prepare(
        network_of(
            [("S1", "X", 3, 1), ("S2", "X", 1, 1), ("X", "T1", 3, 1), ("X", "T2", 1, 1)]
        )
    )
    query = CapacityQuery(
        tuple(_pair(prepared, s, t) for s in ("S1", "S2") for t in ("T1", "T2")),
        OPTIMIZED,
    )
    result = query.run(prepared, workers=2)
    assert result.rows == tuple(
        _pair(prepared, s, t) for s in ("S1", "S2") for t in ("T1", "T2")
    )
    assert result.delivered.tolist() == [[3, 1, 1, 1]]


def test_singleton_self_pair_is_zero():
    row = _capacity(_prepare(_simple_network()), target="S")
    assert row.rows[0].sources == row.rows[0].destinations
    assert row.delivered.tolist() == [[0]]


@pytest.mark.parametrize("ends", [((), (3,)), ((2,), ())])
def test_empty_pair_end_raises(ends):
    prepared = _prepare(_simple_network())
    with pytest.raises(ValueError, match="nonempty distinct"):
        CapacityQuery((Flow(*ends),), OPTIMIZED)
    assert _capacity(prepared).delivered[0, 0] == 2


def test_shortest_support_and_unrestricted_use_all_equal_cost_paths():
    prepared = _prepare(_simple_network())
    shortest = ngc.FlowPolicyConfig(
        routing=ngc.ShortestPaths(allocation=ngc.RouteAllocation.OPTIMIZED)
    )
    assert _capacity(prepared).delivered[0, 0] == 2
    assert _capacity(prepared, forwarding=declared(shortest)).delivered[0, 0] == 2


def test_capacity_requested_details_total_matches():
    row = _capacity(
        _prepare(_simple_network()), outputs=t3api.Outputs(cost_distribution=True)
    )
    assert row.delivered[0, 0] == 2
    assert [
        (bin.marginal_cost, bin.units)
        for bin in row.outputs.cost_distribution[0, 0].bins
    ] == [(2, 2)]


def test_capacity_true_minimum_cut_is_opt_in():
    prepared = _prepare(_simple_network())
    assert _capacity(prepared).outputs.min_cut is None
    row = _capacity(prepared, outputs=t3api.Outputs(min_cut=True))
    cut = row.outputs.min_cut[0, 0]
    assert {
        (labels(prepared.network)[edge.link], direction_name(prepared.network, edge))
        for edge in cut
    } == {
        ("S|A|0", "forward"),
        ("S|B|0", "forward"),
    }
    capacities = {"S|A|0": 1, "S|B|0": 1, "A|T|0": 1, "B|T|0": 1}
    assert (
        sum(capacities[labels(prepared.network)[edge.link]] for edge in cut)
        == row.delivered[0, 0]
        == 2
    )


def test_network_dc_to_dc_reverse_edge_first_hop():
    prepared = _prepare(
        network_of(
            [
                ("A/leaf", "A/dc", 10, 1),
                ("A/leaf", "B/leaf", 10, 1),
                ("B/leaf", "B/dc", 10, 1),
            ]
        )
    )
    row = _capacity(
        prepared,
        source="A/dc",
        target="B/dc",
        outputs=t3api.Outputs(cost_distribution=True),
    )
    assert row.delivered[0, 0] == 10
    assert [
        (bin.marginal_cost, bin.units)
        for bin in row.outputs.cost_distribution[0, 0].bins
    ] == [(3, 10)]


def test_capacity_blind_shortest_model_and_unrestricted_controller():
    prepared = _prepare(
        network_of(
            [
                ("S", "A", 1, 1),
                ("A", "T", 10, 1),
                ("S", "B", 100, 2),
                ("B", "T", 100, 2),
            ]
        )
    )
    shortest = ngc.FlowPolicyConfig(
        routing=ngc.ShortestPaths(allocation=ngc.RouteAllocation.OPTIMIZED)
    )
    assert _capacity(prepared, forwarding=declared(shortest)).delivered[0, 0] == 1
    assert _capacity(prepared).delivered[0, 0] == 101
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        _query(prepared, require_capacity=True)


def test_cost_and_augmented_capacity_bounds():
    with pytest.raises(ValueError, match=r"link_metric\[0\].*4611686018427387904"):
        _prepare(network_of([("S", "T", 10, 2**62)]))
    # Both directed capacities count toward the strict aggregate bound.
    with pytest.raises(ValueError, match="range|capacity|2\\^62|2\\*\\*62"):
        _prepare(network_of([("S", "T", 2**61, 1)]))
    prepared = _prepare(network_of([("S", "T", 5e15, 1)]))
    assert _capacity(prepared).delivered[0, 0] == 5_000_000_000_000_000


def test_declared_unrestricted_capacity_matches_native_config():
    import netgraph_core as ngc

    from ngraph import Flow
    from ngraph.analysis.units import UnitsSettings
    from ngraph.model._typed_network import Network
    from tests.prepared import prepare

    network = Network(("A", "B", "C"), (0, 0, 2), (1, 2, 1), (10, 10, 10), (1, 1, 1))
    model = ngc.FlowPolicyConfig(
        routing=ngc.CentralizedTE(source_allocation=ngc.SourceAllocation.OPTIMIZED)
    )
    pair = (Flow((0,), (1,)),)
    questions = (
        CapacityQuery(pair, t3api.ForwardingModel(t3api.CentralizedTE("optimized"))),
        CapacityQuery(pair, declared(model)),
    )
    prepared = prepare(network, queries=questions, units=UnitsSettings(1))
    for question in questions:
        answer = question.run(
            prepared, workers=1, outputs=t3api.Outputs(edge_flows=True)
        )
        assert answer.delivered.tolist() == [[20]]
        assert answer.outputs.edge_flows.links[0, 0].tolist() == [[10, 0]] * 3

    assert questions[0].forwarding == t3api.ForwardingModel(
        t3api.CentralizedTE("optimized")
    )
    for config in (
        ngc.FlowPolicyConfig(
            routing=ngc.CentralizedTE(source_allocation=ngc.SourceAllocation.OPTIMIZED)
        ),
        model,
    ):
        assert isinstance(config.routing, ngc.CentralizedTE)
        assert config.routing.source_allocation == ngc.SourceAllocation.OPTIMIZED
        assert config.routing.tunnel_count is None
        assert config.admission == ngc.Admission.LOSSLESS


def test_declared_shortest_paths_keep_ecmp_admission():
    from ngraph import Flow
    from ngraph.analysis.placement import PlacementQuery
    from ngraph.analysis.units import UnitsSettings
    from ngraph.model._typed_network import Network
    from ngraph.model.demand import Demand
    from tests.prepared import prepare

    network = Network(("A", "B", "C"), (0, 0, 2), (1, 2, 1), (10, 10, 10), (1, 1, 1))
    demand = Demand(
        "d",
        20,
        Flow((0,), (1,)),
        forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
    )
    assert demand.forwarding == t3api.ForwardingModel(t3api.ShortestPaths())
    prepared = prepare(network, demands={"d": (demand,)}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(prepared, workers=1)
    assert result.delivered.tolist() == [[10]]
