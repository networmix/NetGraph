"""A declared DistributedTE cost ceiling reaches the native model it builds."""

from fractions import Fraction

import netgraph_core as ngc
import pytest

from ngraph import Flow
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import declared
from tests.prepared import link_columns, prepare

KINDS = ("capacity", "placement")


def evaluate_delivery(physical, pair, ceiling, count, offer, question, admission):
    config = declared(
        ngc.FlowPolicyConfig(
            routing=ngc.DistributedTE(ngc.TunnelCount(count), cost_ceiling=ceiling),
            admission=admission,
        )
    )
    if question == "capacity":
        prepared = prepare(physical, units=UnitsSettings(1))
        value = CapacityQuery((pair,), config, offer=offer, design_demand=offer).run(
            prepared, workers=1
        )
    else:
        prepared = prepare(
            physical,
            demands={
                "d": (
                    Demand(
                        "d",
                        offer,
                        Flow(pair.sources, pair.destinations),
                        forwarding=config,
                    ),
                )
            },
            units=UnitsSettings(1),
        )
        value = PlacementQuery("d").run(prepared, workers=1)
    return int(value.delivered[0, 0])


@pytest.mark.parametrize("question", KINDS)
@pytest.mark.parametrize(
    "ceiling,delivered",
    [
        (ngc.AbsoluteCost(1), 0),
        (ngc.AbsoluteCost(2), 2),
        (ngc.CostStretch(1), 0),
        (ngc.CostStretch(2), 2),
    ],
    ids=["absolute-1", "absolute-2", "stretch-1", "stretch-2"],
)
def test_declared_cost_ceilings_admit_only_routes_within_them(
    question, ceiling, delivered
):
    physical = Network(("s", "t"), (0, 0), (1, 1), (1, 4), (1, 2))
    # A two-unit design cannot fit on the cheap one-unit route. Capacity
    # asks for that design, while controlled placement can admit one unit.
    expected = 1 if delivered == 0 and question == "placement" else delivered
    assert (
        evaluate_delivery(
            physical, Flow((0,), (1,)), ceiling, 1, 2, question, ngc.Admission.LOSSLESS
        )
        == expected
    )


# Two routes of capacity 1 each: (a) costs 2 and 3, (b) costs 25 and 29 (two links each).
ROUTES = {
    "a": ((1, 1), (1, 2)),
    "b": ((12, 13), (14, 15)),
}


@pytest.mark.parametrize("question", KINDS)
@pytest.mark.parametrize(
    "network,stretch,delivered",
    [
        # 2 x 3/2 = 3: the cost-3 route is inside the inclusive ceiling.
        ("a", "1.5", 2),
        # 2 x 1.49999999999999999 < 3 exactly; as a binary64 float the stretch is 1.5.
        ("a", "1.49999999999999999", 1),
        # 25 x 29/25 = 29 exactly; the binary64 product is 28.999999999999996.
        ("b", "1.16", 2),
        # 25 x 1.15 = 28.75 < 29.
        ("b", "1.15", 1),
    ],
)
def test_a_decimal_stretch_is_exact_and_inclusive(
    question, network, stretch, delivered
):
    links = [(0, i + 1, 1, a) for i, (a, b) in enumerate(ROUTES[network])]
    links += [(i + 1, 3, 1, b) for i, (a, b) in enumerate(ROUTES[network])]
    physical = Network(("s", "x", "y", "t"), *link_columns(links))
    assert (
        evaluate_delivery(
            physical,
            Flow((0,), (3,)),
            ngc.CostStretch(Fraction(stretch)),
            2,
            2,
            question,
            ngc.Admission.LOSSY,
        )
        == delivered
    )


@pytest.mark.parametrize("question", KINDS)
@pytest.mark.parametrize("factor,delivered", [(1.2, 1), (Fraction(6, 5), 2)])
def test_model_stretch_requires_an_exact_ratio(question, factor, delivered):
    # The binary64 float 1.2 is below exact 6/5, which includes the metric-12 wire.
    network = Network(("s", "t"), (0, 0), (1, 1), (1, 1), (10, 12))
    assert (
        evaluate_delivery(
            network,
            Flow((0,), (1,)),
            ngc.CostStretch(Fraction(factor)),
            2,
            2,
            question,
            ngc.Admission.LOSSY,
        )
        == delivered
    )
