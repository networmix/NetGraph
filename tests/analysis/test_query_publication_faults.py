"""Read analyses publish no partial batch and retry after each growing boundary."""

import importlib
from functools import partial

import pytest

from ngraph import Flow, Outputs
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from tests.prepared import MaxFlow, link_columns, prepare
from tests.result_values import fail_after, snapshot

CASES = [
    ("ngraph.analysis.capacity", "resolve_cases", 1),
    ("netgraph_core", "evaluate_pairs", 1),
    ("ngraph.analysis.capacity", "PairFlow", 5),
]


def readings(table):
    return snapshot(
        [
            (row.result, row.total_cost, row.saturated_boundary)
            for rows in table.rows
            for row in rows
        ]
    )


def fixture(workers):
    network = Network(
        ("m", *(f"s{i}" for i in range(8)), *(f"t{i}" for i in range(8))),
        *link_columns(
            tuple((i, 0, 10, 1) for i in range(1, 9))
            + tuple((0, i, 10, 2) for i in range(9, 17))
        ),
    )
    prepared = prepare(network, units=UnitsSettings(1))
    pairs = tuple(
        Flow((source,), (target,)) for source in range(1, 9) for target in range(9, 17)
    )
    query = MaxFlow(pairs)
    return prepared, partial(
        query.run, prepared, workers=workers, outputs=Outputs(edge_flows=True)
    )


@pytest.mark.parametrize("grown", [False, True])
@pytest.mark.parametrize(
    "workers,module,attribute,occurrence",
    [(workers, *case) for case in CASES for workers in (1, 2)],
)
def test_query_publication_failure_keeps_previous_result_and_same_thread_retry(
    monkeypatch, grown, workers, module, attribute, occurrence
):
    prepared, call = fixture(workers)
    previous = call()
    expected = readings(previous)
    capacities = tuple(int(v) for v in prepared._topology.graph.edge_capacity_units())
    report = prepared.units_report
    if grown:
        assert readings(call()) == expected
    with monkeypatch.context() as patch:
        calls = fail_after(
            patch, importlib.import_module(module), attribute, occurrence
        )
        published = []
        with pytest.raises(MemoryError, match="injected"):
            published.append(call())
        assert not published
        assert len(calls) == occurrence
    assert (
        tuple(int(v) for v in prepared._topology.graph.edge_capacity_units())
        == capacities
    )
    assert prepared.units_report is report
    assert readings(previous) == expected
    assert readings(call()) == expected


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize(
    "module,attribute",
    [
        ("ngraph.analysis.preparation", "_compile_columns"),
        ("ngraph.analysis.preparation", "Prepared"),
        ("ngraph.analysis.preparation", "make_report"),
        ("ngraph.analysis.units", "InputConstraint"),
    ],
)
def test_preparation_publication_failure_and_retry(
    monkeypatch, warm, module, attribute
):
    names = tuple(f"site/{i}" for i in range(48))
    network = Network(names, *link_columns(tuple((i, i + 1, 10, 2) for i in range(47))))
    query = MaxFlow((Flow((0,), (47,)),))
    control = prepare(network, units=UnitsSettings(1))
    inputs = tuple(
        getattr(network, name).tolist()
        for name in (
            "node_names",
            "link_source",
            "link_target",
            "link_capacity",
            "link_metric",
        )
    )

    def answer(bound):
        result = query.run(bound)
        return readings(result), snapshot(bound.units_report)

    expected = answer(control)
    if warm:
        assert answer(prepare(network, units=UnitsSettings(1))) == expected
    with monkeypatch.context() as patch:
        calls = fail_after(patch, importlib.import_module(module), attribute, 1)
        with pytest.raises(MemoryError, match="injected"):
            prepare(network, units=UnitsSettings(1))
        assert len(calls) == 1
    assert (
        tuple(
            getattr(network, name).tolist()
            for name in (
                "node_names",
                "link_source",
                "link_target",
                "link_capacity",
                "link_metric",
            )
        )
        == inputs
    )
    assert answer(control) == expected
    assert answer(prepare(network, units=UnitsSettings(1))) == expected
