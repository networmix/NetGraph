"""Prepared physical graphs, independent endpoint queries, and one native sensitivity batch."""

import pytest

from ngraph import Flow
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from tests.prepared import MaxFlow, prepare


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
    result = MaxFlow(tuple(Flow((s,), (t,)) for s in (0, 1) for t in (0, 2))).run(
        context, workers=1
    )
    assert result.delivered.tolist() == [[0, 5, 3, 3]]
    assert [row is None for row in result.rows[0]] == [True, False, False, False]


def test_group_matrix_has_exact_nine_capacities_without_pseudo_attachments():
    names = tuple(
        prefix + suffix
        for prefix in ("s1", "s2", "s3", "t1", "t2", "t3")
        for suffix in "ab"
    )
    model = Network(names, (0, 2), (6, 8), (1, 2), (1, 1))
    context = prepared(model)
    result = MaxFlow(
        tuple(Flow((s, s + 1), (t, t + 1)) for s in (0, 2, 4) for t in (6, 8, 10))
    ).run(context, workers=1)
    assert result.delivered.tolist() == [[1, 0, 0, 0, 2, 0, 0, 0, 0]]
    assert (
        context._topology.graph.num_edges() == 4
        and context._topology.graph.num_nodes() == 12
    )
