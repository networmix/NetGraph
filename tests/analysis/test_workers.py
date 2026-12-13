"""Public worker defaults have one CPU-count rule across native models."""

import netgraph_core as ngc
import pytest

from ngraph import Flow
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import OPTIMIZED, declared
from tests.prepared import prepare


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
    pairs = (Flow((0,), (1,)),)
    prepared = prepare(
        network,
        demands={
            "load": (Demand("d", 3, Flow((0,), (1,)), forwarding=declared(config)),)
        },
        units=UnitsSettings(1),
    )
    cap = CapacityQuery(pairs, declared(config)).run(prepared, workers=workers)
    placed = PlacementQuery("load").run(prepared, workers=workers)
    assert cap.workers == placed.workers == expected
    assert cap.delivered[0, 0] == 4
    assert placed.delivered.tolist() == [[3]]


@pytest.mark.parametrize("workers", [True, False, 0, -1, 1.5, "many"])
def test_invalid_worker_values_refuse_on_all_public_queries_with_valid_control(workers):
    pairs = (Flow((0,), (1,)),)
    prepared = prepare(
        Network(("A", "B"), (0,), (1,), (1,), (1,)), units=UnitsSettings(1)
    )
    for build in (
        lambda value: CapacityQuery(pairs, OPTIMIZED).run(prepared, workers=value),
    ):
        with pytest.raises(ValueError, match="workers"):
            build(workers)
        assert build(1).workers == 1
        # An exactly integral float is an integer, stored as int.
        assert type(build(2.0).workers) is int and build(2.0).workers == 2
