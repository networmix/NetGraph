"""Capacity, paths and sensitivity use the caller's physical node indices."""

import netgraph_core as ngc
import pytest

from ngraph import Case, DirectedLink, Flow, InputTypeError, Outputs
from ngraph.model._typed_network import Network
from tests.prepared import MaxFlow, prepare_network

AB = Flow((1,), (0,))
BA = Flow((0,), (1,))
AA = Flow((1,), (1,))
DEFAULT = ngc.FlowPolicyConfig(
    routing=ngc.CentralizedTE(source_allocation=ngc.SourceAllocation.OPTIMIZED)
)


def parallel(*, disabled=False):
    # The physical order differs from the name order.
    network = Network(
        node_names=("B", "A"),
        link_source=[1, 1],
        link_target=[0, 0],
        link_capacity=[2, 10],
        link_metric=[1, 1],
    )
    return prepare_network(network, excluded_links=(0,) if disabled else ())


def test_capacity_evaluates_each_occurrence_and_reports_costs_independently(
    monkeypatch,
):
    prepared = parallel()
    observed = []
    solve = ngc.evaluate_pairs

    def evaluate(graph, pairs, options, **kwargs):
        observed.extend(pairs)
        return solve(graph, pairs, options, **kwargs)

    monkeypatch.setattr(ngc, "evaluate_pairs", evaluate)
    requested = [BA, AA, AB, BA]
    large = 1
    query = MaxFlow(requested)
    requested.clear()
    answer = query.run(
        prepared,
        cases=(Case(edges=(DirectedLink(large, 1),)),),
        workers=2,
        outputs=Outputs(cost_distribution=True),
    )
    # The solver sees typed device ranks (A, B); rows remain in caller indices.
    assert observed == [((1,), (0,)), ((0,), (1,)), ((1,), (0,))]
    assert answer.rows[0][1] is None
    assert answer.delivered.tolist() == [[12, 0, 2, 12]]
    for i, amount in ((0, 12), (2, 2), (3, 12)):
        assert [
            (cost.marginal_cost, cost.units)
            for cost in answer.cost_distribution(0, i).bins
        ] == [(1, amount)]


def test_pair_boundaries_are_checked_before_native_dispatch():
    prepared = parallel()
    sources = [1]
    pair = Flow(sources, (0,))
    sources[0] = 0
    assert pair == AB
    for source, target, error, message in (
        ((), (0,), ValueError, "nonempty distinct"),
        ((1, 1), (0,), ValueError, "nonempty distinct"),
        ((1, 0), (0,), ValueError, "disjoint or one node"),
        ((-1,), (0,), ValueError, "integer outside"),
        ((True,), (0,), ValueError, "expected an integer"),
    ):
        with pytest.raises(error, match=message):
            Flow(source, target)
    assert MaxFlow([]).run(prepared).rows == ((),)
    with pytest.raises(InputTypeError) as err:
        MaxFlow([AB, "not a pair"])
    assert err.value.path == ("pairs", 1) and err.value.value == "not a pair"


def test_positional_generator_owns_each_pair():
    pairs = (pair for pair in (AB, BA))
    query = MaxFlow(pairs)
    assert query.query.pairs == (AB, BA)
    assert list(pairs) == []
    assert query.run(parallel()).delivered.tolist() == [[12, 12]]
