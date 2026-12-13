"""Completed failure cases own no masks; only active solves own dense masks."""

import gc
import weakref
from copy import copy
from dataclasses import FrozenInstanceError, fields, replace
from threading import Lock

import netgraph_core as ngc
import pytest

import ngraph as t3api
import ngraph.analysis.capacity as capacity_module
import ngraph.analysis.placement as placement_module
from ngraph import Case, Flow, Outputs
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.cases import resolve_cases
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.topology import _intersect_exclusions
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from ngraph.results import FailureCase
from tests.forwarding_inputs import OPTIMIZED, declared
from tests.prepared import link_columns, prepare, prepare_network
from tests.result_values import snapshot

PAIR = (Flow((0,), (2,)),)
BASELINE = Case()
FAILED_B = Case(nodes=(1,))


def triangle(*, disabled=False, te=False):
    net = Network(
        ("a", "b", "t", "spare") if te else ("a", "b", "t"),
        (0, 0, 1),
        (1, 2, 2),
        (2, 3, 2),
        (1, 5, 2),
        node_local_repair=(False,) * (4 if te else 3),
    )
    policy = (
        t3api.Mesh("te-16", 16, t3api.CentralizedTE("optimized", prefer_headroom=True))
        if te
        else ngc.FlowPolicyConfig(routing=ngc.ShortestPaths())
    )
    demand = Demand(
        "d", 1, Flow((0, 3) if te else (0,), (2,)), forwarding=declared(policy)
    )
    return prepare_network(
        net,
        demands={"d": (demand,)},
        excluded_nodes=(1,) if disabled else (),
    )


def records(prepared, cases):
    return tuple(job.record for job in resolve_cases(prepared._topology, cases))


def without_mask(case):
    assert "eligibility" not in vars(case)
    assert "eligibility" not in dir(case)
    assert not hasattr(case, "eligibility")


def mask_for(prepared, case):
    (job,) = resolve_cases(
        prepared._topology, (case if isinstance(case, Case) else case.pattern,)
    )
    if not job.nodes and not job.edges:
        return prepared._topology.disabled
    return _intersect_exclusions(prepared._topology, job.nodes, job.edges)


def test_factory_and_record_operations_need_no_masks(monkeypatch):
    prepared = triangle()

    def fail(*args, **kwargs):
        raise AssertionError("record operation built a mask")

    monkeypatch.setattr(ngc.Graph, "eligibility", fail)
    baseline, case = records(prepared, (BASELINE, FAILED_B))
    assert [f.name for f in fields(case)] == ["id", "kind", "pattern"]
    assert baseline.kind == "baseline" and baseline.pattern == BASELINE
    assert case.kind == "failure" and case.pattern == FAILED_B
    explicit = FailureCase(case.id, case.kind, case.pattern)
    for record in (baseline, case, explicit, copy(case), replace(case)):
        without_mask(record)
        assert "eligibility" not in repr(record)
        hash(record)
    assert explicit == case == copy(case) == replace(case)
    assert replace(case, pattern=BASELINE).pattern == BASELINE
    with pytest.raises(AttributeError, match="has no attribute 'eligibility'"):
        _ = case.eligibility
    with pytest.raises(TypeError, match="unexpected keyword argument 'eligibility'"):
        FailureCase(case.id, case.kind, case.pattern, eligibility=None)
    with pytest.raises(FrozenInstanceError):
        case.pattern = BASELINE


def test_detached_case_and_copy_do_not_retain_preparation():
    prepared = triangle()
    scenario = weakref.ref(prepared)
    topology = weakref.ref(prepared._topology)
    graph = weakref.ref(prepared._topology.graph)
    (case,) = records(prepared, (FAILED_B,))
    duplicate = copy(case)
    del prepared, case
    gc.collect()
    assert scenario() is topology() is graph() is None
    without_mask(duplicate)
    assert duplicate.pattern == FAILED_B
    assert duplicate == replace(duplicate)


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("nodes, expected", [((1,), 3), ((0, 1, 2), 0)])
def test_failure_mask_preserves_capacity_results(workers, nodes, expected):
    prepared = triangle()
    result = CapacityQuery(PAIR, OPTIMIZED).run(
        prepared, cases=(BASELINE, Case(nodes=nodes)), workers=workers
    )
    assert result.delivered[:, 0].tolist() == [
        5,
        expected,
    ]
    for completed in result.cases:
        without_mask(completed)


@pytest.mark.parametrize("te", [False, True])
def test_disabled_and_failed_nodes_rebuilt_on_physical_and_augmented_graph(te):
    prepared = triangle(disabled=True, te=te)
    assert bool(prepared._topology.pool_heads) == te
    baseline, failed = records(prepared, (BASELINE, Case(nodes=(0,))))
    for case, excluded in [(baseline, {1}), (failed, {0, 1})]:
        mask = mask_for(prepared, case)
        assert mask.node_allowed().tolist() == [
            index not in excluded for index in range(len(prepared.network.node_names))
        ] + [True] * len(prepared._topology.pool_heads)
        expected = []
        for ref in prepared._topology.edge_refs:
            if hasattr(ref, "link"):
                expected.append(
                    prepared.network.link_source[ref.link] not in excluded
                    and prepared.network.link_target[ref.link] not in excluded
                )
            else:
                expected.append(ref.source not in excluded)
        assert mask.edge_allowed().tolist() == expected
    assert mask_for(prepared, baseline) is prepared._topology.disabled


def test_empty_topology_and_inert_already_disabled_failure():
    empty = prepare(Network((), (), (), (), ()), units=UnitsSettings(1))
    case = records(empty, (BASELINE,))[0]
    assert mask_for(empty, case).node_allowed().tolist() == []
    assert mask_for(empty, case).edge_allowed().tolist() == []
    prepared = triangle(disabled=True)
    baseline, failed = records(prepared, (BASELINE, FAILED_B))
    assert failed.pattern == FAILED_B
    original = mask_for(prepared, baseline)
    rebuilt = mask_for(prepared, failed)
    assert original is prepared._topology.disabled
    assert rebuilt.node_allowed().tolist() == original.node_allowed().tolist()
    assert rebuilt.edge_allowed().tolist() == original.edge_allowed().tolist()


def test_link_rebuild_preserves_disabled_links_and_parallel_directions():
    net = Network(
        ("a", "t"),
        *link_columns(((0, 1, 3, 1),) * 3),
    )
    prepared = prepare_network(net, excluded_links=(2,))
    baseline, failed = records(prepared, (BASELINE, Case(links=(0,))))
    for case, blocked in [(baseline, {2}), (failed, {0, 2})]:
        assert mask_for(prepared, case).node_allowed().tolist() == [True, True]
        assert mask_for(prepared, case).edge_allowed().tolist() == [
            ref.link not in blocked for ref in prepared._topology.edge_refs
        ]


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("analysis", ["capacity", "placement"])
def test_case_build_error_leaves_no_partial_analysis_and_retry_succeeds(
    monkeypatch, analysis, workers
):
    prepared = triangle()
    cases = (BASELINE, FAILED_B, Case(nodes=(2,)))
    build = _intersect_exclusions

    def fail(topology, nodes, links):
        if nodes:
            raise MemoryError("mask " + topology.node_names[nodes[0]])
        return build(topology, nodes, links)

    def ask():
        if analysis == "capacity":
            return CapacityQuery(PAIR, OPTIMIZED).run(
                prepared, cases=cases, workers=workers
            )
        return PlacementQuery("d").run(prepared, cases=cases, workers=workers)

    with monkeypatch.context() as context:
        context.setattr(capacity_module, "_intersect_exclusions", fail)
        context.setattr(placement_module, "_intersect_exclusions", fail)
        with pytest.raises(MemoryError, match="^mask b$"):
            ask()
    result = ask()
    assert len(result.cases) == 3
    for value in result.cases:
        without_mask(value if isinstance(value, Case) else value.case)


@pytest.mark.parametrize("analysis", ["capacity", "placement", "replay"])
@pytest.mark.parametrize("workers", [1, 2])
def test_only_running_cases_hold_masks_and_results_retain_no_masks(
    monkeypatch, analysis, workers
):
    prepared = triangle()
    # More distinct patterns than workers, including an all-physical-nodes failure.
    cases = (
        BASELINE,
        Case(nodes=(0,)),
        FAILED_B,
        Case(nodes=(2,)),
        Case(nodes=(0, 1, 2)),
    )
    build = _intersect_exclusions
    live, peak = 0, 0
    gate = Lock()

    def released():
        nonlocal live
        with gate:
            live -= 1

    def observe(*args):
        nonlocal live, peak
        mask = build(*args)
        if mask is not prepared._topology.disabled:
            with gate:
                live += 1
                peak = max(peak, live)
            weakref.finalize(mask, released)
        return mask

    monkeypatch.setattr(capacity_module, "_intersect_exclusions", observe)
    monkeypatch.setattr(placement_module, "_intersect_exclusions", observe)
    if analysis == "capacity":
        result = CapacityQuery(PAIR, OPTIMIZED).run(
            prepared,
            cases=cases,
            workers=workers,
            outputs=Outputs(cost_distribution=True),
        )
    else:
        query = PlacementQuery("d")
        if analysis == "replay":
            captured = query.run(
                prepared, outputs=Outputs(forwarding=True)
            ).outputs.forwarding[0]
            result = captured._run(cases=cases, workers=workers)
        else:
            result = query.run(
                prepared,
                cases=cases,
                workers=workers,
                outputs=Outputs(cost_distribution=True),
            )
    assert len(result.cases) > workers
    assert live == 0 and 0 < peak <= (1 if analysis == "capacity" else workers)
    assert snapshot(result)
    for i, value in enumerate(result.cases):
        record = value if isinstance(value, Case) else value.case
        pattern = record if isinstance(record, Case) else record.pattern
        without_mask(record)
        mask = mask_for(prepared, record)
        expected = [n not in pattern.nodes for n in range(3)]
        assert mask.node_allowed().tolist() == expected
        if pattern.nodes == (0, 1, 2):
            delivered = result.delivered[i, 0]
            assert delivered == 0
