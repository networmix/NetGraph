"""Typed case masks and input-order publication."""

import pytest

from ngraph import Case
from ngraph.analysis.cases import resolve_cases
from ngraph.analysis.topology import _intersect_exclusions
from ngraph.analysis.units import UnitsSettings
from ngraph.analysis.workers import schedule_cases
from ngraph.model._typed_network import Network
from tests.prepared import prepare


def topology():
    network = Network(("a", "b", "t"), (0, 0, 1), (1, 2, 2), (2, 3, 2), (1, 5, 2))
    return prepare(network, units=UnitsSettings(1))._topology


def test_failed_physical_link_excludes_both_native_directions():
    graph = topology()
    baseline, failed = resolve_cases(graph, (Case(), Case(links=(1,))))
    assert failed.record.pattern.links == (1,)
    forward, reverse = graph.link_edges[1]
    failed_mask = _intersect_exclusions(graph, failed.nodes, failed.edges)
    assert not failed_mask.edge_allowed()[forward]
    assert not failed_mask.edge_allowed()[reverse]
    assert graph.disabled.edge_allowed().all()
    for workers in (1, 2):
        assert schedule_cases(
            (baseline, failed), lambda job: job.record.id, workers
        ) == (
            "case-000000",
            "case-000001",
        )


def test_lowest_case_error_is_independent_of_worker_completion_and_retry():
    graph = topology()
    jobs = resolve_cases(graph, (Case(), Case(nodes=(0,)), Case(nodes=(1,))))
    assert len(jobs) >= 3

    def fail(job):
        if job.record.kind != "baseline":
            raise ValueError(job.record.id)
        return job.record.id

    for workers in (1, 3):
        with pytest.raises(ValueError, match="case-000001"):
            schedule_cases(jobs, fail, workers)
        assert schedule_cases(jobs, lambda job: job.record.id, workers) == tuple(
            job.record.id for job in jobs
        )
