"""Typed capacity questions and demand rosters can share prepared ingress."""

import netgraph_core as ngc
import pytest

import ngraph as t3api
from ngraph import Flow, Outputs, SyntheticIngress
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import declared
from tests.prepared import prepare

OWNER = 0


@pytest.fixture
def counted_te():
    return t3api.Mesh("te", 16, t3api.CentralizedTE("optimized", prefer_headroom=True))


def network(first=10):
    return Network(("a1", "a2", "t"), (0, 1), (2, 2), (first, 6), (1, 1))


def ask(config, sources=(0, 1), **fields):
    return CapacityQuery((Flow(sources, (2,)),), declared(config), **fields)


def solve(prepared, question, *, costs=False):
    return question.run(prepared, workers=1, outputs=Outputs(cost_distribution=costs))


def test_counted_optimized_te_over_combined_sources_asks_its_private_pool(counted_te):
    question = ask(counted_te)
    prepared = prepare(network(), queries=(question,), units=UnitsSettings(1))
    value = solve(prepared, question)
    # Ten tunnels of one unit through a1 and six through a2.
    assert value.delivered[0, 0] == 16
    assert value.ingress == (SyntheticIngress(OWNER, 0), SyntheticIngress(OWNER, 1))
    assert {(OWNER, None): 3} in [
        graph.pool_heads for graph in prepared._graphs.values()
    ]


def test_a_pooled_capacity_row_reports_its_pool_and_cost_domain(counted_te):
    question = ask(counted_te)
    value = solve(
        prepare(network(), queries=(question,), units=UnitsSettings(1)),
        question,
        costs=True,
    )
    assert value.ingress == (SyntheticIngress(OWNER, 0), SyntheticIngress(OWNER, 1))
    report = value.outputs.cost_distribution[0, 0]
    assert report.cost_domain == "analysis_graph"
    assert [(b.cost, b.physical_path_cost, b.delivered_units) for b in report.bins] == [
        (2, 1, 16)
    ]


def test_a_single_source_and_uncounted_te_do_not_get_a_pool(counted_te):
    first = ask(counted_te, (0,))
    second = ask(
        ngc.FlowPolicyConfig(
            routing=ngc.CentralizedTE(source_allocation=ngc.SourceAllocation.OPTIMIZED)
        )
    )
    prepared = prepare(network(32), queries=(first, second), units=UnitsSettings(1))
    assert not prepared._topology.pool_heads
    first, second = solve(prepared, first), solve(prepared, second)
    assert not first.ingress
    assert first.delivered[0, 0] == 32
    assert not second.ingress and second.delivered[0, 0] == 38


def test_a_library_question_matches_its_planned_graph(counted_te):
    load = Demand("d|0", 4, Flow((0, 1), (2,)), forwarding=declared(counted_te))
    prepared = prepare(network(), demands={"d": (load,)}, units=UnitsSettings(1))
    value = solve(prepared, ask(counted_te))
    assert value.ingress == (SyntheticIngress(OWNER, 0), SyntheticIngress(OWNER, 1))
    assert value.delivered[0, 0] == 16
    planned = prepare(
        network(),
        queries=(ask(counted_te),),
        demands={"d": (load,)},
        units=UnitsSettings(1),
    )
    assert solve(planned, ask(counted_te)).ingress == value.ingress


def test_a_library_question_without_a_plan_builds_its_pool(counted_te):
    prepared = prepare(network(), units=UnitsSettings(1))
    assert solve(prepared, ask(counted_te)).delivered[0, 0] == 16
    question = CapacityQuery((Flow((0,), (2,)), Flow((1,), (2,))), declared(counted_te))
    pairwise = question.run(prepared, workers=1)
    assert not pairwise.ingress


def test_a_planned_query_has_its_own_sources(counted_te):
    physical = Network(
        ("a1", "a2", "t", "other"), (0, 1, 3), (2, 2, 2), (10, 6, 8), (1, 1, 1)
    )
    load = Demand("d|0", 1, Flow((0, 3), (2,)), forwarding=declared(counted_te))
    question = ask(counted_te)
    prepared = prepare(
        physical, queries=(question,), demands={"d": (load,)}, units=UnitsSettings(1)
    )
    value = solve(prepared, question)
    assert value.ingress == (SyntheticIngress(OWNER, 0), SyntheticIngress(OWNER, 1))
    assert value.delivered[0, 0] == 16
