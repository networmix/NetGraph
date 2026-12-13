"""Capacity, paths and sensitivity use the caller's physical node indices."""

import netgraph_core as ngc
import pytest

import ngraph as t3api
from ngraph import Case, DirectedLink, Flow, InputTypeError, Outputs
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from tests.forwarding_inputs import OPTIMIZED, declared
from tests.prepared import prepare, prepare_network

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
    query = CapacityQuery(requested, OPTIMIZED)
    requested.clear()
    answer = query.run(
        prepared,
        cases=(Case(edges=(DirectedLink(large, 1),)),),
        workers=2,
        outputs=Outputs(cost_distribution=True),
    )
    # The solver sees typed device ranks (A, B); rows remain in caller indices.
    assert observed == [((1,), (0,)), ((0,), (1,)), ((1,), (0,))]
    assert answer.rows == (BA, AA, AB, BA)
    assert answer.termination[0, 1] == t3api.Termination.NOT_RUN
    assert answer.delivered.tolist() == [[12, 0, 2, 12]]
    for i, amount in ((0, 12), (2, 2), (3, 12)):
        assert [
            (cost.marginal_cost, cost.units)
            for cost in answer.outputs.cost_distribution[0, i].bins
        ] == [(1, amount)]
    assert CapacityQuery([AB], OPTIMIZED, offer=0).run(prepared).delivered.tolist() == [
        [0]
    ]


def test_planned_shared_ingress_uses_the_exact_source_set():
    network = Network(("B", "T", "A"), (2, 0), (1, 1), (10, 6), (1, 1))
    preset = t3api.Mesh(
        "te-16", 16, t3api.CentralizedTE("optimized", prefer_headroom=True)
    )
    combined = Flow((2, 0), (1,))
    one = Flow((2,), (1,))
    query = CapacityQuery([combined, one], forwarding=declared(preset))
    bare = prepare(network, units=UnitsSettings(1))
    bare_result = query.run(bare, workers=1, outputs=Outputs(cost_distribution=True))
    assert bare_result.delivered.tolist() == [[16, 0]]
    prepared = prepare(network, units=UnitsSettings(1), queries=(query,))
    result = query.run(prepared, workers=1, outputs=Outputs(cost_distribution=True))
    # An unpooled head cannot install sixteen one-unit tunnels on ten units.
    assert result.delivered.tolist() == [[16, 0]]
    assert result.ingress == (
        t3api.SyntheticIngress(0, 0),
        t3api.SyntheticIngress(0, 2),
    )
    (cost,) = result.outputs.cost_distribution[0, 0].bins
    assert (cost.cost, cost.physical_path_cost, cost.delivered_units) == (2, 1, 16)
    assert not CapacityQuery([combined], OPTIMIZED).run(prepared).ingress
    with pytest.raises(ValueError, match="node index outside the network, got 3"):
        CapacityQuery([Flow((3,), (1,))], OPTIMIZED).run(prepared)


def test_pair_boundaries_are_checked_before_native_dispatch(monkeypatch):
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
    assert CapacityQuery([], OPTIMIZED).run(prepared).rows == ()
    for constructor, evaluate, args, native in (
        (CapacityQuery, lambda p, q: q.run(p), (OPTIMIZED,), "evaluate_pairs"),
    ):
        assert evaluate(prepared, constructor([AB], *args))
        with pytest.raises(InputTypeError) as err:
            constructor([AB, "not a pair"], *args)
        assert err.value.path == ("pairs", 1) and err.value.value == "not a pair"
        with monkeypatch.context() as patch:

            def fail(*args, **kwargs):
                pytest.fail("evaluation began before all pairs were checked")

            patch.setattr(ngc, native, fail)
            with pytest.raises(
                ValueError, match=r"pairs\[1\].destinations\[0\]: node index outside"
            ):
                evaluate(prepared, constructor([AB, Flow((0,), (2,))], *args))


@pytest.mark.parametrize(
    ("constructor", "evaluate", "args"),
    [
        (CapacityQuery, lambda p, q: q.run(p), (OPTIMIZED,)),
    ],
)
def test_positional_generator_owns_each_pair(constructor, evaluate, args):
    prepared = parallel()
    pairs = (pair for pair in (AB, BA))
    query = constructor(pairs, *args)
    assert query.pairs == (AB, BA)
    assert list(pairs) == []
    answer = evaluate(prepared, query)
    if isinstance(answer, t3api.CapacityAnalysis):
        assert answer.rows == (AB, BA)
    else:
        assert answer.pairs == (AB, BA)
