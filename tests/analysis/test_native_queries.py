"""Direct capacity batching and signed sensitivity, with independent flow/cut checks."""

import netgraph_core as ngc
import pytest

import ngraph as t3api
from ngraph import Case, Flow, Outputs
from ngraph.analysis.capacity import CapacityQuery
from ngraph.model._typed_network import Network
from tests.controller.helpers import labels
from tests.controller.helpers import network as physical
from tests.flow_oracle import EDGES, closest_source_cut, enumerate_optimum
from tests.forwarding_inputs import OPTIMIZED
from tests.prepared import direction_name, prepare_network

AT = Flow((0,), (2,))
ST = Flow((0,), (1,))
ABT = Flow((0, 1), (2,))


def prepared():
    return prepare_network(
        physical([("a", "b", 2, 1), ("b", "t", 2, 2), ("a", "t", 3, 5)])
    )


def test_capacity_cases_match_independent_optima_costs_and_closest_cut():
    context = prepared()
    wire_names = labels(context.network)
    cases = (Case(), Case(nodes=(1,)), Case(links=(wire_names.index("a|t|0"),)))
    result = CapacityQuery((AT,), OPTIMIZED).run(
        context,
        cases=cases,
        workers=2,
        outputs=Outputs(
            edge_flows=True, min_cut=True, cost_distribution=True, cost=True
        ),
    )
    assert len(result.cases) == 3
    assert result.cases == cases
    assert result.rows == (AT,)
    assert (
        result.requested.tolist() == [[-1]] * 3 and result.admission[0] == "controlled"
    )
    for c, case in enumerate(cases):
        nodes_down = tuple(context.network.node_names[i] for i in case.nodes)
        links_down = tuple(wire_names[i] for i in case.links)
        optimum, cost, vector = enumerate_optimum(
            99, [e[4] for e in EDGES], nodes_down, links_down, False
        )
        assert (result.delivered[c, 0], result.outputs.cost[c, 0]) == (optimum, cost)
        actual = {
            (label, direction): int(units)
            for label, (a, b) in zip(
                wire_names, result.outputs.edge_flows.links[c, 0], strict=True
            )
            for direction, units in (("forward", a), ("reverse", b))
        }
        assert (
            tuple(actual[(link, direction)] for link, direction, *_ in EDGES) == vector
        )
        cut = {
            (wire_names[edge.link], direction_name(context.network, edge))
            for edge in result.outputs.min_cut[c, 0]
        }
        assert cut == closest_source_cut(vector, nodes_down, links_down)
        assert (
            sum(
                capacity
                for link, direction, _, _, capacity, _ in EDGES
                if (link, direction) in cut
            )
            == optimum
        )
        report = result.outputs.cost_distribution[c, 0]
        assert report.kind == "marginal_curve"
        assert sum(item.units for item in report.bins) == optimum
        assert sum(item.units * item.marginal_cost for item in report.bins) == cost
    finite = CapacityQuery((AT,), OPTIMIZED, offer=1).run(
        context, workers=1, outputs=Outputs(edge_flows=True, min_cut=True, cost=True)
    )
    assert finite.delivered.tolist() == finite.requested.tolist() == [[1]]
    assert finite.admission[0] == "controlled" and finite.outputs.cost[0, 0] == 3
    assert finite.outputs.min_cut[0, 0] == t3api.Unavailable("inapplicable")
    assert finite.outputs.cost_distribution is None


def test_matrix_one_native_batch_per_case_and_diagonal_rows_are_domain_values(
    monkeypatch,
):
    context = prepared()
    calls = []
    original = ngc.evaluate_pairs

    def batch(graph, pairs, options, **kwargs):
        calls.append(tuple(pairs))
        return original(graph, pairs, options, **kwargs)

    monkeypatch.setattr(ngc, "evaluate_pairs", batch)
    monkeypatch.setattr(
        ngc,
        "evaluate_demand",
        lambda *args, **kwargs: pytest.fail("matrix used a scalar Python loop"),
    )
    result = CapacityQuery(
        tuple(Flow((s,), (t,)) for s in range(3) for t in range(3)), OPTIMIZED
    ).run(context, workers=2)
    assert len(calls) == 1 and len(calls[0]) == 6
    assert result.rows == tuple(Flow((s,), (t,)) for s in range(3) for t in range(3))
    assert result.termination[0, ::4].tolist() == [t3api.Termination.NOT_RUN] * 3
    assert result.delivered.tolist() == [[0, 4, 5, 4, 0, 4, 5, 4, 0]]


def test_an_exact_native_total_above_2_53_reaches_rows_as_integers():
    # At q = 1/2: A->T twice (capacities 2^52 and 0.5, 2^53 and 1 units) and B->T 1 (2
    # units). The unrestricted maximum flow from both sources saturates every link: A
    # delivers 2^53 + 1, B 2, in all 2^53 + 3. Neither 2^53 + 1 nor 2^53 + 3 is a binary64
    # value, so a per-source or total amount passed through a float would differ.
    network = Network(("A", "B", "T"), (0, 0, 1), (2, 2, 2), (2**52, 0.5, 1), (1, 1, 1))
    context = prepare_network(network, q=0.5)
    analysis = CapacityQuery((ABT,), OPTIMIZED).run(
        context,
        workers=1,
        outputs=Outputs(
            by_source=True, by_tunnel=True, plan=True, calls=True, drops_by_edge=True
        ),
    )
    assert analysis.delivered.tolist() == [[2**53 + 3]]
    names = context._topology.node_names
    assert [
        (names[s.source], s.delivered) for s in analysis.outputs.by_source[0, 0]
    ] == [
        ("A", 2**53 + 1),
        ("B", 2),
    ]
