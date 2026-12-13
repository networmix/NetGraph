"""Directional physical inputs and shared endpoints at the typed API boundary."""

from fractions import Fraction

import numpy as np
import pytest

import ngraph as ng
import ngraph as t3api
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.topology import _Ingress
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network, RoutingDomain
from ngraph.model.demand import Demand, Split
from tests.forwarding_inputs import OPTIMIZED, declared
from tests.prepared import native_topology, prepare
from tests.prepared import prepare as ng_prepare


def converged(answer):
    return [case.states["converged"].rows for case in answer.cases]


def test_sending_end_selects_capacity_path_and_case():
    net = Network(("SAT", "GW"), (0,), (1,), ((100, 0),), (1,))
    p = ng_prepare(net, units=UnitsSettings(1))
    down, up = ng.Flow((0,), (1,)), ng.Flow((1,), (0,))
    query = CapacityQuery((down, up), OPTIMIZED)
    assert query.run(
        p, cases=(ng.Case(), ng.Case(edges=(ng.DirectedLink(0, from_=0),)))
    ).delivered.tolist() == [[100, 0], [0, 0]]
    with pytest.raises(ng.InputError) as found:
        CapacityQuery((down,), OPTIMIZED).run(
            p, cases=(ng.Case(edges=(ng.DirectedLink(0, from_=2),)),)
        )
    assert found.value.path == ("cases", 0, "edges", 0, "from_")
    assert found.value.reason == "sending node is not an end of the link"
    assert CapacityQuery((down,), OPTIMIZED).run(p).delivered.tolist() == [[100]]


def test_columns_own_distinct_facts_and_reject_self_links():
    directional = np.array([[2**53 + 1, 0]], dtype=np.int64)
    facts = [True, None]
    domain_nodes = [0]
    net = Network(
        ("A", "B"),
        (0,),
        (1,),
        directional,
        (1,),
        facts,
        (False, None),
        (RoutingDomain(domain_nodes),),
    )
    directional[0, 0], facts[0], domain_nodes[0] = 0, False, 1
    assert net.link_capacity.tolist() == [[2**53 + 1, 0]]
    assert net.node_local_repair == (True, None)
    assert net.node_switchover == (False, None)
    assert net.routing_domains == (RoutingDomain((0,)),)
    assert Network((), (), (), (), ()).node_switchover is None
    with pytest.raises(ng.InputError) as found:
        Network(("A",), (0,), (0,), (1,), (1,))
    assert found.value.path == ("link_target", 0)
    assert not hasattr(Network, "from_links")
    assert not hasattr(ng, "Pair")


def test_directional_range_uses_only_actual_copies():
    def net(pair):
        return Network(("A", "B"), (0,), (1,), (pair,), (1,))

    p = ng_prepare(net((2**61, 0)), units=UnitsSettings(1))
    assert p.units_report.augmented_capacity_sum_units == 2**61
    with pytest.raises(ng.UnitRangeError) as found:
        ng_prepare(net((2**61, 2**61)), units=UnitsSettings(1))
    assert (found.value.units, found.value.path) == (
        2**62,
        ("network", "link_capacity"),
    )


def test_pooled_sources_use_their_own_directional_capacity():
    net = Network(("S0", "S1", "T"), (0, 1), (2, 2), ((10, 0), (5, 0)), (1, 1))
    flow = ng.Flow((0, 1), (2,))
    policy = ng.Mesh(
        "te-up-to-256",
        256,
        t3api.CentralizedTE("optimized", prefer_headroom=True),
        up_to=True,
    )
    query = CapacityQuery((flow,), forwarding=declared(policy))
    demand = Demand("traffic", 15, flow, forwarding=declared(policy))
    prepared = ng_prepare(
        net, units=UnitsSettings(1), demands={"d": (demand,)}, queries=(query,)
    )
    capacity = query.run(prepared, workers=1)
    result = PlacementQuery("d").run(prepared, workers=1)
    assert capacity.delivered[0, 0] == result.delivered[0, 0] == 15
    assert capacity.ingress == (ng.SyntheticIngress(0, 0), ng.SyntheticIngress(0, 1))

    both_ends = Network(("A", "B"), (0,), (1,), ((2, 10),), (1,))
    topology = native_topology(both_ends, 1, (_Ingress(0, (0, 1)),))
    capacities = topology.graph.edge_capacity_units()
    assert {
        ref.source: int(capacities[edge])
        for edge, ref in enumerate(topology.edge_refs)
        if isinstance(ref, ng.SyntheticIngress)
    } == {0: 3, 1: 11}


def test_case_amount_cannot_raise_either_direction():
    net = Network(("A", "B"), (0,), (1,), ((100, 10),), (1,))
    prepared = ng_prepare(net, units=UnitsSettings(1))
    flows = (ng.Flow((0,), (1,)), ng.Flow((1,), (0,)))
    good = (ng.Case(), ng.Case(capacities={0: 8}))
    with pytest.raises(ng.InputError) as found:
        CapacityQuery(flows, OPTIMIZED).run(
            prepared, cases=(*good, ng.Case(capacities={0: 50}))
        )
    assert found.value.path == ("cases", 2, "capacities", 0)
    assert found.value.reason == "capacity exceeds the prepared link capacity"
    assert found.value.value == 50
    result = CapacityQuery(flows, OPTIMIZED).run(prepared, cases=good)
    assert result.delivered.tolist() == [
        [100, 10],
        [8, 8],
    ]


def test_routing_domain_requires_at_least_one_node():
    with pytest.raises(ng.InputError) as found:
        RoutingDomain(())
    assert found.value.path == ("nodes",)
    assert found.value.reason == "expected nonempty distinct node indices"
    assert found.value.value == ()
    assert RoutingDomain((0,)).nodes == (0,)


def test_column_reaction_and_direction_errors_keep_their_positions():
    fields = (("A", "B"), (0,), (1,))
    for bandwidth, metric, options, path in (
        (((1, -1),), (1,), {}, ("link_capacity", 0, 1)),
        ((1,), ((1, 0),), {}, ("link_metric", 0, 1)),
        ((1,), (1,), {"node_local_repair": (False, 1)}, ("node_local_repair", 1)),
        ((1,), (1,), {"node_switchover": (None,)}, ("node_switchover",)),
        (
            (1,),
            (1,),
            {"routing_domains": (RoutingDomain((2,)),)},
            ("routing_domains", 0, "nodes", 0),
        ),
    ):
        with pytest.raises(ng.InputError) as found:
            Network(*fields, bandwidth, metric, **options)
        assert found.value.path == path
    valid = Network(
        *fields, ((1, 0),), ((1, 2),), routing_domains=(RoutingDomain((1,)),)
    )
    assert valid.routing_domains[0].transit is False
    with pytest.raises(ng.InputError) as found:
        RoutingDomain((1, 0, np.int64(1)))
    assert found.value.path == ("nodes", 2)
    assert found.value.reason == "expected nonempty distinct node indices"
    assert found.value.value == 1


@pytest.mark.parametrize("destinations", [(1, 2), (0, 1)])
def test_flow_refuses_more_than_a_singleton_overlap(destinations):
    with pytest.raises(ng.InputError) as found:
        ng.Flow((0, 1), destinations)
    assert found.value.path == ("destinations",)
    assert found.value.reason == "sources and destinations must be disjoint or one node"
    assert ng.Flow((0,), (0,)).destinations == (0,)


def test_one_flow_record_and_whole_unit_split_at_scale():
    net = Network(("A", "B"), (0, 0), (1, 1), (2, 10), (1, 1))
    diagonal, route = ng.Flow((0,), (0,)), ng.Flow((0,), (1,))
    ecmp = ng.ForwardingModel(ng.ShortestPaths())
    invalid = Demand("bad", 0, Split((route, diagonal)), ecmp)
    good = Demand("tree", 5, Split((route, route)), ecmp)
    with pytest.raises(ng.InputError) as refused:
        ng_prepare(net, demands={"d": (invalid,)})
    assert refused.value.path == ("demands", "d", 0, "flows", "children", 1)
    p = ng_prepare(
        net,
        units=UnitsSettings(1),
        demands={
            "d": (good,),
            "separate": (
                Demand("first", 3, route, ecmp),
                Demand("second", 2, route, ecmp),
            ),
        },
    )
    with pytest.raises(ng.InputError) as refused:
        prepare(p.network, units=UnitsSettings(p.q), demands={"d2": (invalid,)})
    assert refused.value.path == ("demands", "d2", 0, "flows", "children", 1)
    question = CapacityQuery((diagonal, route), OPTIMIZED)
    rows = question.run(p, cases=(ng.Case(), ng.Case(links=(1,))))
    assert rows.delivered.tolist() == [[0, 12], [0, 2]]
    assert rows.termination[:, 0].tolist() == [ng.Termination.NOT_RUN] * 2
    for scale, expected in ((1, [3, 2]), (Fraction(7, 10), [2, 2])):
        placed = PlacementQuery("d", scale=scale).run(p)
        assert placed.requested.tolist() == [expected]
    separate = PlacementQuery("separate", scale=Fraction(7, 10)).run(p)
    # Independent parents ceil 3*0.7 and 2*0.7 before placing.
    assert separate.requested.tolist() == [[3, 2]]


def test_preset_pooling_requires_multiple_sources():
    # Both rows have the same physical cut of 12. The second source has no
    # physical links but remains a member of the first row's declared pool.
    net = Network(("S0", "S1", "T"), (0,), (2,), (12,), (1,))
    singleton = ng.Flow((0,), (2,))
    combined = ng.Flow((0, 1), (2,))
    query = CapacityQuery(
        (combined, singleton),
        forwarding=ng.Mesh(
            "te-up-to-256",
            256,
            t3api.CentralizedTE("optimized", prefer_headroom=True),
            up_to=True,
        ),
    )
    p = ng_prepare(net, units=UnitsSettings(1), queries=(query,))
    result = query.run(p, workers=1)
    assert result.delivered.tolist() == [[12, 12]]
    assert result.ingress == (ng.SyntheticIngress(0, 0), ng.SyntheticIngress(0, 1))
