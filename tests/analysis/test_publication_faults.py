"""Python allocation and publication failures leave native input unchanged before retry."""

import importlib
from concurrent.futures import ThreadPoolExecutor
from threading import Lock, get_ident

import netgraph_core as ngc
import pytest

import ngraph as t3api
from ngraph import Case, Flow, Outputs
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model.demand import Demand
from tests.forwarding_inputs import declared
from tests.placement_fixture import network_of
from tests.prepared import prepare

BOUNDARIES = (
    ("netgraph_core", "Claim", 3, False),
    ("netgraph_core", "LspSet", 1, False),
    ("netgraph_core", "place_priority", 1, True),
    ("netgraph_core", "OutputOptions", 1, False),
    ("ngraph.analysis.placement", "_Draw", 3, False),
    ("ngraph.analysis.placement_values", "_placement_cost_distribution", 3, False),
    ("ngraph.analysis.placement", "_Evaluation", 1, False),
    ("ngraph.analysis.placement_values", "EdgeValues", 1, False),
    ("ngraph.analysis.placement_values", "OutputValues", 1, False),
    ("ngraph.analysis.placement_values", "PlacementAnalysis", 1, False),
    ("ngraph.analysis.placement", "schedule_cases", 1, True),
)


def _prepared():
    network = network_of(
        [("S", "R", 12, 1), ("R", "T", 12, 2)], nodes=tuple(f"N{i}" for i in range(6))
    )
    shortest = ngc.FlowPolicyConfig(routing=ngc.ShortestPaths())
    tunnels = ngc.FlowPolicyConfig(routing=ngc.DistributedTE(ngc.TunnelCount(1)))
    by_name = {label: index for index, label in enumerate(network.node_names)}
    specs = tuple(
        Demand(
            f"owner-{index:02}",
            2,
            Flow((by_name["S"],), (by_name["T"],)),
            forwarding=declared(shortest if index < 8 else tunnels),
            priority=int(index >= 8),
        )
        for index in range(16)
    )
    return prepare(network, demands={"load": specs}, units=UnitsSettings(1))


def _assert_answer(value):
    assert len(value.cases) == 65
    assert [case.nodes for case in value.cases] == [
        (),
        *((i % 6,) for i in range(64)),
    ]
    assert [row.demand for row in value.rows] == [f"owner-{i:02}" for i in range(16)]
    # Eight equal asks of two share twelve units before any tunnel starts.
    assert value.delivered.tolist() == [[2] * 4 + [1] * 4 + [0] * 8] * 65
    assert value.reference.tolist() == [2] * 16
    assert not value.source_drops.any() and not value.edge_drops.any()


@pytest.mark.parametrize("boundary", BOUNDARIES, ids=lambda row: row[0] + "." + row[1])
@pytest.mark.parametrize("warm", [False, True], ids=["cold", "grown"])
@pytest.mark.parametrize("workers", [1, 2])
def test_publication_fault_cleanup_and_retry(boundary, warm, workers, monkeypatch):
    prepared = _prepared()
    cases = (Case(), *(Case(nodes=(i % 6,)) for i in range(64)))
    query = PlacementQuery("load")
    flags = Outputs(edge_flows=True, edge_reservations=True, cost_distribution=True)
    original_place = ngc.place_priority
    inputs, snapshots, published, threads = [], [], [], []
    lock = Lock()

    def place(*args, **kwargs):
        budgets = tuple(kwargs[key] for key in ("service", "reservable"))
        inputs.extend((budget, budget.copy()) for budget in budgets)
        result = original_place(*args, **kwargs)
        snapshots.extend(result.rows.values())
        return result

    monkeypatch.setattr(ngc, "place_priority", place)

    def invoke():
        threads.append(get_ident())
        value = query.run(prepared, cases=cases, workers=workers, outputs=flags)
        published.append(value)
        return value

    module_name, name, ordinal, after = boundary
    target = importlib.import_module(module_name)
    original = getattr(target, name)
    calls, fired = 0, False

    def fail(*args, **kwargs):
        nonlocal calls, fired
        with lock:
            calls += 1
            inject = calls == ordinal
            if inject:
                fired = True
        if inject and not after:
            raise MemoryError("publication:" + name)
        value = original(*args, **kwargs)
        if inject:
            raise MemoryError("publication:" + name)
        return value

    # One outer thread survives warm-up, failure and retry. With workers1 the
    # native caller/scratch thread is identical throughout. With workers2 each
    # public call additionally exercises cleanup across independent case workers.
    with ThreadPoolExecutor(max_workers=1) as executor:
        if warm:
            _assert_answer(executor.submit(invoke).result(timeout=30))
        count_before = len(published)
        with monkeypatch.context() as patch:
            patch.setattr(target, name, fail)
            with pytest.raises(MemoryError, match="publication:" + name):
                executor.submit(invoke).result(timeout=30)
        assert fired and calls >= ordinal
        assert len(published) == count_before
        assert all((current == before).all() for current, before in inputs)
        _assert_answer(executor.submit(invoke).result(timeout=30))
    assert len(set(threads)) == 1
    assert inputs and snapshots
    assert all((current == before).all() for current, before in inputs)
    # Native result arrays outlive the private placement transaction.
    assert any(value.delivered == 2 for value in snapshots)
    for value in snapshots:
        assert value.edge_flows is not None and value.edge_reservations is not None
        assert sum(int(amount) for amount in value.edge_flows) == 2 * value.delivered


def test_each_case_enters_its_own_native_priority_call(monkeypatch):
    # Cases are independent, with no mutable placement state shared by calls.
    from ngraph.analysis import placement

    network = network_of([("S", "T", 4, 1), ("S", "R", 4, 1), ("R", "T", 4, 1)])
    prepared = prepare(
        network,
        demands={
            "load": (
                Demand(
                    "load|0",
                    6,
                    Flow((1,), (2,)),
                    forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
                ),
            )
        },
        units=UnitsSettings(1),
    )
    cases = (Case(), *(Case(links=(i,)) for i in range(3)))
    real = ngc.place_priority
    created = []
    lock = Lock()

    def place(graph, *args, **kwargs):
        value = real(graph, *args, **kwargs)
        with lock:
            created.append((get_ident(), value))
        return value

    monkeypatch.setattr(placement.ngc, "place_priority", place)

    def answers(workers):
        created.clear()
        result = PlacementQuery("load").run(prepared, cases=cases, workers=workers)
        return result, result.delivered.tolist()

    serial, serial_rows = answers(1)
    assert len(serial.cases) == 4  # baseline and each of the three single-link failures
    assert len(created) == 4 and len({id(v) for _, v in created}) == 4
    parallel, parallel_rows = answers(3)
    assert len(created) == 4 and len({id(v) for _, v in created}) == 4
    assert parallel_rows == serial_rows
