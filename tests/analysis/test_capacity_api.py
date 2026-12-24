"""Typed capacity questions, exact cuts and converged sensitivity."""

import pytest

import ngraph as t3api
from ngraph import Flow
from ngraph.analysis.units import UnitsSettings
from tests.controller.helpers import labels
from tests.placement_fixture import network_of
from tests.prepared import MaxFlow, direction_name, prepare


def _prepare(network):
    return prepare(network, units=UnitsSettings(1))


def _simple_network():
    return network_of(
        [("S", "A", 1, 1), ("A", "T", 1, 1), ("S", "B", 1, 1), ("B", "T", 1, 1)]
    )


def _pair(prepared, source, target):
    indices = prepared._topology.node_id_by_name
    return Flow((indices[source],), (indices[target],))


def _query(prepared, source="S", target="T"):
    return MaxFlow((_pair(prepared, source, target),))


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
    assert row.delivered[0, 0] == 2
    assert [
        (bin.marginal_cost, bin.units) for bin in row.cost_distribution(0, 0).bins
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
    query = MaxFlow(
        tuple(_pair(prepared, s, t) for s in ("S1", "S2") for t in ("T1", "T2"))
    )
    result = query.run(prepared, workers=2)
    assert result.delivered.tolist() == [[3, 1, 1, 1]]


def test_singleton_self_pair_is_zero():
    row = _capacity(_prepare(_simple_network()), target="S")
    assert row.rows == ((None,),)
    assert row.delivered.tolist() == [[0]]


@pytest.mark.parametrize("ends", [((), (3,)), ((2,), ())])
def test_empty_pair_end_raises(ends):
    prepared = _prepare(_simple_network())
    with pytest.raises(ValueError, match="nonempty distinct"):
        MaxFlow((Flow(*ends),))
    assert _capacity(prepared).delivered[0, 0] == 2


def test_capacity_requested_details_total_matches():
    row = _capacity(
        _prepare(_simple_network()), outputs=t3api.Outputs(cost_distribution=True)
    )
    assert row.delivered[0, 0] == 2
    assert [
        (bin.marginal_cost, bin.units) for bin in row.cost_distribution(0, 0).bins
    ] == [(2, 2)]


def test_capacity_true_minimum_cut_is_opt_in():
    prepared = _prepare(_simple_network())
    assert _capacity(prepared).read("min_cut")[0, 0] is None
    row = _capacity(prepared, outputs=t3api.Outputs(min_cut=True))
    cut = row.edges("min_cut")[0, 0]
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
        (bin.marginal_cost, bin.units) for bin in row.cost_distribution(0, 0).bins
    ] == [(3, 10)]


def test_cost_and_augmented_capacity_bounds():
    with pytest.raises(ValueError, match=r"link_metric\[0\].*4611686018427387904"):
        _prepare(network_of([("S", "T", 10, 2**62)]))
    # Both directed capacities count toward the strict aggregate bound.
    with pytest.raises(ValueError, match="range|capacity|2\\^62|2\\*\\*62"):
        _prepare(network_of([("S", "T", 2**61, 1)]))
    prepared = _prepare(network_of([("S", "T", 5e15, 1)]))
    assert _capacity(prepared).delivered[0, 0] == 5_000_000_000_000_000


def test_maximum_flow_leaves_the_shortest_path_when_it_is_full():
    prepared = _prepare(
        network_of([("A", "B", 10, 1), ("A", "C", 10, 1), ("C", "B", 10, 1)])
    )
    answer = _capacity(
        prepared, source="A", target="B", outputs=t3api.Outputs(edge_flows=True)
    )
    assert answer.delivered.tolist() == [[20]]
    loads = dict(
        zip(labels(prepared.network), answer.links("edge_flows")[0, 0], strict=True)
    )
    assert {name: max(load) for name, load in loads.items()} == dict.fromkeys(loads, 10)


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
