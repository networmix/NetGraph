"""Preparation ownership, input collection, range and diagonal model validation."""

from fractions import Fraction

import netgraph_core as core
import pytest

import ngraph as ng
from ngraph import (
    CentralizedTE,
    DirectedLink,
    DistributedTE,
    Flow,
    ForwardingModel,
    Mesh,
    ShortestPaths,
    SyntheticIngress,
    Termination,
)
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import OPTIMIZED, declared
from tests.prepared import link_columns, prepare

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


def one_link():
    return Network(("s", "t"), (0,), (1,), (1,), (1,))


T1 = Mesh("m", 1, DistributedTE())
T1_WITH_MINIMUM = Mesh("m", 1, DistributedTE(min_unreserved_bandwidth=0.001))


@pytest.mark.parametrize(
    "fields,label,q",
    [
        ({"offer": 0.0626}, ("queries", 0, "offer"), 2**-14),
        (
            {"design_demand": 0.0626, "forwarding": T1},
            ("queries", 0, "design_demand"),
            2**-14,
        ),
        (
            {"design_demand": 1, "forwarding": T1_WITH_MINIMUM},
            ("queries", 0, "forwarding", "routing", "min_unreserved_bandwidth"),
            2**-20,
        ),
    ],
    ids=["offer", "design", "minimum"],
)
def test_preparation_collects_every_capacity_query_amount(fields, label, q):
    query = CapacityQuery(PAIR, **({"forwarding": OPTIMIZED} | fields))
    prepared = prepare(one_link(), queries=(query,))
    report = prepared.units_report
    assert prepared._topology.q == q and report.target_met
    assert report.input_bound.path == label


@pytest.mark.parametrize("valid", [False, True])
def test_diagonal_capacity_validates_the_same_model_as_other_pairs(valid):
    n = Network(("a", "b"), (0,), (1,), (10,), (1,))
    model = ForwardingModel(
        ShortestPaths(allocation="weighted", edge_weights="w"),
        weights={"w": ((DirectedLink(0 if valid else 8, 0), 1),)},
    )
    p = prepare(n, units=UnitsSettings(1))
    query = CapacityQuery((Flow((0,), (0,)),), declared(model))
    if valid:
        answer = query.run(p, workers=1)
        assert answer.rows == (Flow((0,), (0,)),)
        assert answer.termination.tolist() == [[Termination.NOT_RUN]]
        result = query.run(
            prepare(n, queries=(query,), units=UnitsSettings(1)), workers=1
        )
        assert result.termination.tolist() == [[Termination.NOT_RUN]]
    else:
        with pytest.raises(ValueError, match="unknown link"):
            query.run(p, workers=1)
        with pytest.raises(ValueError, match="unknown link"):
            prepare(n, queries=(query,), units=UnitsSettings(1))
        with pytest.raises(ValueError, match="unknown link"):
            CapacityQuery(PAIR, declared(model)).run(p, workers=1)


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


def capacity_rosters(config, large_first=False, singletons=False):
    net = Network(
        ("s0", "s1", "s2", "t"), *link_columns(tuple((i, 3, 10, 1) for i in range(3)))
    )
    sources = ((1, 2), (0,)) if large_first else ((0,), (1, 2))
    if singletons:
        sources = ((0,), (1,), (2,))
    return net, CapacityQuery(
        tuple(Flow(group, (3,)) for group in sources), declared(config)
    )


def one_tunnel(allocation):
    return Mesh("te", 1, CentralizedTE(allocation.name.lower()))


@pytest.mark.parametrize("large_first", [False, True])
def test_every_relevant_roster_is_validated_at_prepare(large_first):
    config = ForwardingModel(
        ShortestPaths(multipath=False, tie_break="higher_capacity")
    )
    net, query = capacity_rosters(config, large_first)
    with pytest.raises(ng.InputError) as error:
        prepare(net, queries=(query,), units=UnitsSettings(1))
    assert error.value.path == ("queries", 0, "forwarding", "routing", "tie_break")
    assert error.value.reason == (
        "ShortestPaths with multiple input sources requires "
        "tie_break=FEWER_HOPS when multipath=False"
    )


@pytest.mark.parametrize("large_first", [False, True])
def test_counted_optimized_capacity_pools_only_the_combined_row(large_first):
    net, query = capacity_rosters(
        one_tunnel(core.SourceAllocation.OPTIMIZED), large_first
    )
    prepared = prepare(net, queries=(query,), units=UnitsSettings(1))
    result = query.run(prepared)
    assert result.delivered.tolist() == [[10, 10]]
    owner = 0 if large_first else 1
    assert result.ingress == (SyntheticIngress(owner, 1), SyntheticIngress(owner, 2))


@pytest.mark.parametrize(
    "allocation,singletons,expected",
    [
        (core.SourceAllocation.EQUAL, False, [10, 20]),
        (core.SourceAllocation.OPTIMIZED, True, [10, 10, 10]),
    ],
)
def test_valid_rosters_prepare_and_execute(allocation, singletons, expected):
    net, query = capacity_rosters(one_tunnel(allocation), singletons=singletons)
    p = prepare(net, queries=(query,), units=UnitsSettings(1))
    result = query.run(p)
    assert not p._topology.pool_heads
    assert result.delivered.tolist() == [expected]


def test_lossy_single_source_is_not_refused():
    # S0's two physical links pass 1 + 3 units out of offer 30.
    net = Network(("S0", "S1", "T"), (0, 0, 1), (2, 2, 2), (1, 3, 1), (1, 2, 10))
    config = Mesh("lossy", 3, CentralizedTE("optimized"), admission="none")
    flow = Flow((0,), (2,))
    question = CapacityQuery((flow,), declared(config), offer=30)
    prepared = prepare(
        net,
        demands={"d": (Demand("d", 30, flow, forwarding=declared(config)),)},
        queries=(question,),
        units=UnitsSettings(1),
    )
    result = question.run(prepared, workers=1)
    assert not result.ingress and result.delivered[0, 0] == 4


def test_support_single_source_is_not_refused():
    # S1's only route in the support is its 10-unit link to T.
    net = Network(("S0", "S1", "T"), (0, 1), (2, 2), (2, 10), (1, 1))
    seed = Demand(
        "d",
        12,
        Flow((0, 1), (2,)),
        forwarding=Mesh("te", 16, CentralizedTE("optimized", prefer_headroom=True)),
    )
    prepared = prepare(net, demands={"d": (seed,)})
    topology = prepared._topology
    config = Mesh(
        "supported",
        16,
        CentralizedTE("optimized", prefer_headroom=True, support="links"),
        supports={"links": tuple(DirectedLink(i, i) for i in range(2))},
    )
    flow = Flow((1,), (2,))
    question = CapacityQuery((flow,), declared(config))
    value = question.run(prepared, workers=1)
    assert not value.ingress
    assert int(value.delivered[0, 0]) * value.q == 10
    prepared = prepare(
        prepared.network,
        units=UnitsSettings(prepared.q),
        demands={"one": (Demand("d", 12, flow, forwarding=declared(config)),)},
    )
    roster = prepared.rosters["one"]
    placed = PlacementQuery(roster.name).run(prepared, workers=1)
    assert not placed.ingress
    assert int(placed.delivered[0, 0]) * Fraction(topology.q) == 10
