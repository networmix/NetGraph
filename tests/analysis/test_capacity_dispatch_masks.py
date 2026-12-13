"""The same physical failure must reach scalar, batch and fixed-program calls."""

import netgraph_core as ngc
import pytest

from ngraph import (
    Case,
    Flow,
    ForwardingModel,
    Outputs,
    PinnedRoutes,
    RouteSpec,
    Unavailable,
)
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.controller.helpers import labels
from tests.forwarding_inputs import OPTIMIZED, declared
from tests.prepared import prepare


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("failed", ["node", "link"])
@pytest.mark.parametrize("dispatch", ["scalar", "batch", "pinned"])
def test_case_mask_is_used_by_every_native_dispatch(
    monkeypatch, workers, failed, dispatch
):
    network = Network(("m", "s", "t"), (1, 0, 1), (0, 2, 2), (4, 4, 3), (1, 2, 5))
    pair = Flow((1,), (2,))
    route = ForwardingModel(
        PinnedRoutes(("r",)), routes={"r": RouteSpec(nodes=(1, 0, 2))}
    )
    demands = (Demand("r", 5, Flow((1,), (2,)), forwarding=declared(route)),)
    prepared = prepare(network, demands={"fixed": demands}, units=UnitsSettings(1))
    cut = Case(nodes=(0,)) if failed == "node" else Case(links=(1,))
    config = (
        route if dispatch == "pinned" else CapacityQuery((pair,), OPTIMIZED).forwarding
    )
    pairs_in_query = (pair, pair) if dispatch == "batch" else (pair,)
    original_pairs, original_scalar = ngc.evaluate_pairs, ngc.evaluate_demand
    calls = []

    def pairs(*args, **kwargs):
        calls.append("batch")
        return original_pairs(*args, **kwargs)

    def scalar(*args, **kwargs):
        calls.append("scalar")
        return original_scalar(*args, **kwargs)

    monkeypatch.setattr(ngc, "evaluate_pairs", pairs)
    monkeypatch.setattr(ngc, "evaluate_demand", scalar)
    value = CapacityQuery(
        pairs_in_query, declared(config), offer=5 if dispatch == "pinned" else None
    ).run(
        prepared,
        cases=(Case(), cut),
        workers=workers,
        outputs=Outputs(edge_flows=True, cost_distribution=True, cost=True),
    )
    assert calls == ["batch" if dispatch == "batch" else "scalar"] * 2
    assert len(value.cases) == 2
    assert value.rows == pairs_in_query
    for index in range(len(value.cases)):
        loads = value.outputs.edge_flows.links[index]
        if dispatch == "batch":
            assert value.delivered[index, 1] == value.delivered[index, 0]
            assert loads[1].tolist() == loads[0].tolist()
        report = value.outputs.cost_distribution[index, 0]
        cost = value.outputs.cost[index, 0]
        cheap, direct = (
            ((4, 0) if dispatch == "pinned" else (4, 3))
            if index == 0
            else ((0, 0) if dispatch == "pinned" else (0, 3))
        )
        assert value.delivered[index, 0] == cheap + direct
        if dispatch == "pinned":
            assert cost == Unavailable("inapplicable")
            assert [
                (part.cost, part.physical_path_cost, part.delivered_units)
                for part in report.bins
            ] == ([(3, 3, cheap)] if cheap else [])
        else:
            assert cost == cheap * 3 + direct * 5
            assert sum(part.marginal_cost * part.units for part in report.bins) == cost
        actual = {
            (label, direction): amount
            for label, (a, b) in zip(labels(network), loads[0], strict=True)
            for direction, amount in (("forward", a), ("reverse", b))
        }
        expected = {
            (identity, direction): 0
            for identity in labels(network)
            for direction in ("forward", "reverse")
        }
        expected.update(
            {
                ("s|m|0", "forward"): cheap,
                ("m|t|0", "forward"): cheap,
                ("s|t|0", "forward"): direct,
            }
        )
        assert actual == expected
    assert value.cases[1] == cut
