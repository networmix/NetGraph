"""Worker budgets and scheduling for native models."""

import netgraph_core as ngc
import pytest

from ngraph import Flow
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import declared
from tests.prepared import MaxFlow, prepare


@pytest.mark.parametrize(
    "model",
    [
        ngc.ShortestPaths(),
        ngc.CentralizedTE(source_allocation=ngc.SourceAllocation.OPTIMIZED),
    ],
)
@pytest.mark.parametrize("workers,expected", [("auto", 3), (1, 1), (2, 2)])
def test_worker_resolution_and_native_semantic_control(
    model, workers, expected, monkeypatch
):
    import os

    monkeypatch.setattr(os, "cpu_count", lambda: 3)
    network = Network(("s", "t"), (0,), (1,), (4,), (2,))
    config = ngc.FlowPolicyConfig(routing=model)
    prepared = prepare(
        network,
        demands={
            "load": (Demand("d", 3, Flow((0,), (1,)), forwarding=declared(config)),)
        },
        units=UnitsSettings(1),
    )
    placed = PlacementQuery("load").run(prepared, workers=workers)
    assert placed.workers == expected
    assert placed.delivered.tolist() == [[3]]


@pytest.mark.parametrize("workers", [True, False, 0, -1, 1.5, "many"])
def test_maximum_flow_refuses_invalid_workers(workers):
    query = MaxFlow((Flow((0,), (1,)),))
    prepared = prepare(
        Network(("A", "B"), (0,), (1,), (1,), (1,)), units=UnitsSettings(1)
    )
    with pytest.raises(ValueError, match="workers"):
        query.run(prepared, workers=workers)
    for valid in ("auto", 1, 2.0):
        assert query.run(prepared, workers=valid).delivered.tolist() == [[1]]


@pytest.mark.parametrize("workers", ["auto", 3])
@pytest.mark.parametrize("admission", ["none", "controlled"])
def test_case_pool_depends_on_how_priorities_call_core(workers, admission, monkeypatch):
    import os
    from unittest.mock import patch

    import ngraph as ng
    from ngraph.analysis import placement
    from ngraph.analysis.max_scale import MaxScaleQuery
    from tests.prepared import run_scale

    monkeypatch.setattr(os, "cpu_count", lambda: 3)
    policy = ng.ForwardingModel(ng.ShortestPaths(), admission=admission)
    prepared = prepare(
        Network(("s", "t"), (0,), (1,), (6,), (1,)),
        demands={"d": tuple(Demand(n, 2, Flow((0,), (1,)), policy) for n in "ab")},
        units=UnitsSettings(1),
    )
    cases = (ng.Case(), ng.Case(links=(0,)))
    with patch.object(
        placement, "ThreadPoolExecutor", wraps=placement.ThreadPoolExecutor
    ) as pool:
        placed = PlacementQuery("d").run(prepared, cases=cases, workers=workers)
        scales = run_scale(MaxScaleQuery("d"), prepared, cases=cases, workers=workers)
    assert placed.workers == 3
    assert placed.delivered.tolist() == [[2, 2], [0, 0]]
    assert [result.scale for result in scales] == [1.5, None]
    assert [call.kwargs["max_workers"] for call in pool.call_args_list] == (
        [] if admission == "none" else [2, 2]
    )
