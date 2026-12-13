"""Prepared physical graphs, independent endpoint queries, and one native sensitivity batch."""

from dataclasses import FrozenInstanceError

import netgraph_core as ngc
import pytest

from ngraph import Flow, Termination
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from tests.forwarding_inputs import OPTIMIZED
from tests.prepared import prepare


def network(cost=1):
    return Network(("S1", "S2", "T1"), (0, 1), (2, 2), (5, 3), (cost, 1))


def prepared(model=None):
    return prepare(network() if model is None else model, units=UnitsSettings(1))


def test_fractional_cost_refuses_where_it_is_given_with_link_label_and_control():
    with pytest.raises(
        ValueError, match=r"^link_metric\[0\]: expected an integer, got 2\.5$"
    ):
        network(cost=2.5)
    assert prepared(network(cost=2))._topology.graph.num_edges() == 4


def test_pair_matrix_retains_singleton_self_and_independent_cross_rows():
    context = prepared()
    result = CapacityQuery(
        tuple(Flow((s,), (t,)) for s in (0, 1) for t in (0, 2)), OPTIMIZED
    ).run(context, workers=1)
    assert result.rows == tuple(Flow((s,), (t,)) for s in (0, 1) for t in (0, 2))
    assert result.delivered.tolist() == [[0, 5, 3, 3]]
    assert result.termination[0, 0] == Termination.NOT_RUN


def test_diagonal_rows_are_distinct_immutable_values_with_success_control():
    context = prepared()
    value = CapacityQuery(
        tuple(Flow((s,), (t,)) for s in range(3) for t in range(3)), OPTIMIZED
    ).run(context, workers=1)
    diagonal = [row for row in value.rows if row.sources == row.destinations]
    assert [row.sources for row in diagonal] == [(0,), (1,), (2,)]
    assert len({id(row) for row in diagonal}) == 3
    with pytest.raises(FrozenInstanceError):
        diagonal[0].sources = (1,)
    assert value.delivered[0, ::4].tolist() == [0, 0, 0]
    assert value.termination[0, ::4].tolist() == [Termination.NOT_RUN] * 3
    assert value.delivered[0, 2] == 5


def config():
    return ngc.FlowPolicyConfig(
        routing=ngc.CentralizedTE(source_allocation=ngc.SourceAllocation.OPTIMIZED)
    )


def test_group_matrix_has_exact_nine_capacities_without_pseudo_attachments():
    names = tuple(
        prefix + suffix
        for prefix in ("s1", "s2", "s3", "t1", "t2", "t3")
        for suffix in "ab"
    )
    model = Network(names, (0, 2), (6, 8), (1, 2), (1, 1))
    context = prepared(model)
    result = CapacityQuery(
        tuple(Flow((s, s + 1), (t, t + 1)) for s in (0, 2, 4) for t in (6, 8, 10)),
        OPTIMIZED,
    ).run(context, workers=1)
    assert result.delivered.tolist() == [[1, 0, 0, 0, 2, 0, 0, 0, 0]]
    assert not result.ingress
    assert (
        context._topology.graph.num_edges() == 4
        and context._topology.graph.num_nodes() == 12
    )


def two_routes():
    # s-a-t costs 2 and s-b-t costs 4, capacity 10 each: maximum flow 20, the shortest
    # route alone 10.
    return Network(
        ("a", "b", "s", "t"),
        (2, 0, 2, 1),
        (0, 3, 1, 3),
        (10, 10, 10, 10),
        (1, 1, 2, 2),
    )


def test_a_named_support_binds_to_each_preparation():
    import ngraph as ng

    physical = Network(("a", "t"), (0, 0), (1, 1), (10, 10), (1, 3))
    model = ng.ForwardingModel(
        ng.CentralizedTE("optimized", support="only"),
        supports={"only": (ng.DirectedLink(0, 0),)},
    )
    q = CapacityQuery((Flow((0,), (1,)),), model)
    for _ in range(2):
        result = q.run(prepare(physical, units=UnitsSettings(1)), workers=1)
        assert result.delivered[0, 0] == 10
