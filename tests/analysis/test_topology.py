"""Labels, finite ranges and ownership independently of native input positions."""

from dataclasses import FrozenInstanceError

import pytest

import ngraph as t3api
from ngraph import Case, DirectedLink, Flow, SyntheticIngress
from ngraph.analysis.cases import resolve_cases
from ngraph.analysis.topology import _Ingress, _intersect_exclusions
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.prepared import native_topology, prepare


def sample(cost=1):
    return Network(("a", "m", "z"), (2, 0, 0), (0, 1, 1), (4, 2, 3), (5, cost, 2))


def test_nodes_outgoing_edge_identity_reverse_parallel_and_ownership():
    n = sample()
    topology = native_topology(n, 1)
    assert topology.node_names == ("a", "m", "z")
    expected = {}
    for link, (a, b, cap, cost) in enumerate(
        zip(n.link_source, n.link_target, n.link_capacity, n.link_metric, strict=True)
    ):
        source, target = n.node_names[a], n.node_names[b]
        expected[DirectedLink(link, a)] = (source, target, cap[0], cost[0])
        expected[DirectedLink(link, b)] = (target, source, cap[1], cost[1])
    graph = topology.graph
    for i, ref in enumerate(topology.edge_refs):
        s, t, cap, cost = expected[ref]
        assert int(graph.edge_sources()[i]) == topology.node_id_by_name[s]
        assert int(graph.edge_destinations()[i]) == topology.node_id_by_name[t]
        assert int(graph.edge_capacity_units()[i]) == cap
        assert int(graph.edge_costs()[i]) == cost
    capacities = tuple(int(value) for value in graph.edge_capacity_units())
    with pytest.raises(ValueError):
        n.link_capacity[0] = 40
    assert tuple(int(value) for value in graph.edge_capacity_units()) == capacities
    assert not hasattr(topology, "_network")
    with pytest.raises(TypeError):
        topology.node_id_by_name["a"] = 2
    with pytest.raises(FrozenInstanceError):
        topology.q = 2


def test_physical_failure_both_directions_and_directed_exclusion_control():
    topology = native_topology(sample(), 1)
    forward, reverse = topology.link_edges[1]
    (case,) = resolve_cases(topology, (Case(links=(1,)),))
    physical = _intersect_exclusions(topology, case.nodes, case.edges).edge_allowed()
    assert not physical[forward] and not physical[reverse]
    directed = topology.graph.eligibility(excluded_edges=[forward]).edge_allowed()
    assert not directed[forward] and directed[reverse]
    assert topology.disabled.edge_allowed().all()


def test_finite_pools_outgoing_sums_positive_cost_and_private_head():
    topology = native_topology(sample(), 1, (_Ingress(0, (0, 1)), _Ingress(1, (0,))))
    assert set(topology.node_id_by_name) == {"a", "m", "z"}
    assert topology.graph.num_nodes() == 5
    caps, costs = topology.graph.edge_capacity_units(), topology.graph.edge_costs()
    found = {
        ref: (int(caps[i]), int(costs[i]))
        for i, ref in enumerate(topology.edge_refs)
        if isinstance(ref, SyntheticIngress)
    }
    assert found == {
        SyntheticIngress(0, 0): (10, 1),
        SyntheticIngress(0, 1): (6, 1),
        SyntheticIngress(1, 0): (10, 1),
    }
    assert int(caps.sum()) == 18 + 10 + 6 + 10
    assert int(costs.sum()) == 16 + 3


@pytest.mark.parametrize("cost", [0, -1, True, 0.5, float("nan"), float("inf"), 2**62])
def test_bad_cost_labels_and_control(cost):
    n = sample()
    previous = n.link_metric.copy()
    with pytest.raises(ValueError, match=r"^link_metric\[1\]: .*got "):
        sample(cost)
    assert n.link_metric.tolist() == previous.tolist()
    control = sample(2.0)
    assert control.link_metric.tolist() == [[5, 5], [2, 2], [2, 2]]
    assert native_topology(control, 1).graph.num_edges() == 6


def test_augmented_capacity_sum_refuses_even_when_each_entry_is_legal():
    n = Network(("a", "b"), (0,), (1,), (2**60,), (1,))
    assert int(native_topology(n, 1).graph.edge_capacity_units().sum()) == 2**61
    with pytest.raises(ValueError, match="augmented capacity sum"):
        native_topology(n, 1, (_Ingress(0, (0, 1)), _Ingress(1, (0,))))


def test_pool_attachments_at_q_2_minus_13_are_finite_and_inside_the_range():
    # At q = 2^-13 a capacity of 100 is 819,200 units. Each source's private ingress
    # attachment is its outgoing capacity plus one unit,
    # cost 1. Graph sum: four directed link edges and two attachments of 819,201 =
    # 4,915,202 < 2^62. The old cost-0 sentinel of 10^15 would be 8.192e18 > 2^62.
    physical = Network(("s1", "s2", "t"), (0, 1), (2, 2), (100, 100), (1, 1))
    demand = Demand(
        "d",
        150,
        Flow((0, 1), (2,)),
        forwarding=t3api.Mesh(
            "te-16", 16, t3api.CentralizedTE("optimized", prefer_headroom=True)
        ),
    )
    topology = prepare(
        physical, demands={"d": (demand,)}, units=UnitsSettings(2**-13)
    )._topology
    assert topology.q == 2**-13
    caps, costs = topology.graph.edge_capacity_units(), topology.graph.edge_costs()
    found = {
        topology.node_names[ref.source]: (int(caps[i]), int(costs[i]))
        for i, ref in enumerate(topology.edge_refs)
        if isinstance(ref, SyntheticIngress)
    }
    assert found == {"s1": (819201, 1), "s2": (819201, 1)}
    assert int(caps.sum()) == 4915202 < 2**62
