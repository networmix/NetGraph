"""Preparation ownership, input collection, range and diagonal model validation."""

import pytest

from ngraph import (
    CentralizedTE,
    DistributedTE,
    Flow,
    Mesh,
)
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import declared
from tests.prepared import prepare

PAIR = (Flow((0,), (1,)),)


def test_the_range_screen_counts_the_private_pool_ingress():
    # Link capacity C = 1.5 * 2^40, both directions, and the pool ingress C:
    # 4.5 * 2^40 / q < 2^62 holds from 2^-19 (the physical sum alone allows
    # 2^-20). The input 0.0005 asks q<=1e-6 (2^-20); the pool forces q=2^-19.
    net = Network(("s", "t", "spare"), (0,), (1,), (1649267441664,), (1,))
    load = Demand(
        "d|0",
        0.0005,
        Flow((0, 2), (1,)),
        forwarding=Mesh("te", 16, CentralizedTE("optimized", prefer_headroom=True)),
    )
    prepared = prepare(net, demands={"d": (load,)})
    report = prepared.units_report
    assert prepared._topology.q == 2**-19 and not report.target_met
    assert report.augmented_capacity_sum_units == 9 * 2**40 * 2**18 + 2


def test_a_minimum_unreserved_bandwidth_is_an_input_amount():
    # The minimum must fit: p * 0.001 = 1e-6 -> 2^-20.
    model = Mesh("m", 1, DistributedTE(min_unreserved_bandwidth=0.001))
    load = Demand("d|0", 1, Flow((0,), (1,)), forwarding=declared(model))
    prepared = prepare(
        Network(("s", "t"), (0,), (1,), (10,), (1,)), demands={"d": (load,)}
    )
    report = prepared.units_report
    assert prepared._topology.q == 2**-20
    assert report.input_bound.path == (
        "demands",
        "d",
        0,
        "forwarding",
        "routing",
        "min_unreserved_bandwidth",
    )


T1 = Mesh("m", 1, DistributedTE())
T1_WITH_MINIMUM = Mesh("m", 1, DistributedTE(min_unreserved_bandwidth=0.001))


def test_preparation_shares_the_input_records_without_copying_them():
    amounts = [1]
    source = Network(("a", "t"), (0,), (1,), (amounts[0],), (3,))
    prepared = prepare(source, units=UnitsSettings(1))
    assert prepared.network is source
    with pytest.raises(ValueError, match="read-only"):
        source.link_capacity[0] = 2
    amounts[0] = 2
    assert prepared.network.link_capacity.tolist() == [[1, 1]]
    replacement = Network(("a", "t"), (0,), (1,), (amounts[0],), (3,))
    assert prepare(
        replacement, units=UnitsSettings(1)
    ).network.link_capacity.tolist() == [[2, 2]]
