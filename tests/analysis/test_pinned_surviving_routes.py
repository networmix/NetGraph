"""Pinned eligibility retains compiled paths and splits over surviving entries."""

import pytest

from ngraph import (
    Case,
    DirectedLink,
    Flow,
    ForwardingModel,
    Outputs,
    PinnedRoutes,
    RouteSpec,
)
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import declared
from tests.prepared import prepare


def test_failed_pinned_route_gets_zero_and_survivor_gets_full_offer():
    network = Network(
        ("s", "a", "b", "t"),
        (0, 1, 0, 2),
        (1, 3, 2, 3),
        (20, 20, 20, 20),
        (1, 1, 1, 1),
    )
    model = ForwardingModel(
        PinnedRoutes(("a", "b")),
        routes={"a": RouteSpec(nodes=(0, 1, 3)), "b": RouteSpec(nodes=(0, 2, 3))},
    )
    prepared = prepare(
        network,
        demands={
            "d": (Demand("pin", 10, Flow((0,), (3,)), forwarding=declared(model)),)
        },
        units=UnitsSettings(1),
    )
    result = PlacementQuery("d").run(
        prepared,
        cases=(Case(), Case(nodes=(1,))),
        workers=1,
        outputs=Outputs(by_tunnel=True, drops_by_edge=True),
    )
    assert [
        [f.assigned for f in cells] for cells in result.outputs.by_tunnel[:, 0]
    ] == [[5, 5], [0, 10]]
    assert result.delivered.tolist() == [[10], [10]]
    assert result.outputs.drops_by_edge[1, 0] == ()
    assert result.admitted.tolist() == [[10], [10]]


def test_named_pinned_dag_refuses_two_weight_operands():
    from ngraph import InputError
    from ngraph.model.demand import PinnedDAG

    network = Network(("s", "t"), (0,), (1,), (20,), (1,))
    declaration = ForwardingModel(
        PinnedDAG("support", allocation="weighted"),
        supports={"support": (DirectedLink(0, 0),)},
    )
    assert prepare(
        network, demands={"d": (Demand("d", 1, Flow((0,), (1,)), declaration),)}
    )
    with pytest.raises(InputError) as error:
        PinnedDAG(
            "support", allocation="weighted", edge_weights="w", residual=((1, 0),)
        )
    assert error.value.path == ("residual",)
    assert error.value.reason == "write edge_weights or residual"
