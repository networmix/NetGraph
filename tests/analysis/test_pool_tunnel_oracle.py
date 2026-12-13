"""Independent two-route integer-slot oracles for lossless TE pools."""

from dataclasses import replace
from fractions import Fraction

import netgraph_core as ngc
import pytest

from ngraph import CentralizedTE, Flow, Mesh, Outputs
from ngraph.analysis.cases import resolve_cases
from ngraph.analysis.outputs import physical_result
from ngraph.analysis.placement import (
    PlacementQuery,
    policy_roster,
    remove_policies,
    replace_matrix,
)
from ngraph.analysis.topology import _intersect_exclusions
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network, SyntheticIngress
from ngraph.model.demand import Demand
from tests.controller.helpers import physical_case
from tests.forwarding_inputs import declared
from tests.prepared import prepare

FIXED = Mesh("fixed", 16, CentralizedTE("optimized", prefer_headroom=True))
UP_TO = Mesh("up-to", 256, CentralizedTE("optimized", prefer_headroom=True), up_to=True)


def count_vectors(count, cheap, wide, size):
    """Every integer path-count vector, tested against both path bottlenecks."""
    return tuple(
        (left, count - left)
        for left in range(count + 1)
        if left * size <= cheap and (count - left) * size <= wide
    )


def fluid_oracle(count, cheap, wide):
    # The only simple routes from h terminate at t: h-s1-t or h-s2-t.
    candidates = []
    for left in range(count + 1):
        right = count - left
        limits = []
        if left:
            limits.append(Fraction(cheap, left))
        if right:
            limits.append(Fraction(wide, right))
        candidates.append(min(limits))
    return max(candidates)


def integer_oracle(count, cheap, wide, design):
    fractional = fluid_oracle(count, cheap, wide)
    maximum = fractional.numerator // fractional.denominator
    if maximum == 0:
        return fractional, 0, 0, (0, 0), 0
    working = min(maximum, max(1, (design + count - 1) // count))
    vectors = count_vectors(count, cheap, wide, working)
    # J=2*ncheap+4*nwide; the cheaper vector is unique in these witnesses.
    vector = min(vectors, key=lambda row: 2 * row[0] + 4 * row[1])
    # Native's canonical decomposition puts the lower-id cheap route first.
    route_capacities = (cheap,) * vector[0] + (wide,) * vector[1]
    route_group = (0,) * vector[0] + (1,) * vector[1]
    maximum_offer = 0
    for offer in range(cheap + wide + 1):
        base, remainder = divmod(offer, count)
        carried = [0, 0]
        for index, group in enumerate(route_group):
            carried[group] += base + (index < remainder)
        if carried[0] <= cheap and carried[1] <= wide:
            maximum_offer = offer
    assert len(route_capacities) == count
    return fractional, maximum, working, vector, maximum_offer


def up_to_oracle(limit, cheap, wide, design):
    best = None
    for count in range(1, limit + 1):
        row = integer_oracle(count, cheap, wide, design)
        score = row[4]
        if best is None or score > best[1][4]:
            best = (count, row)
        if score >= design:
            return count, row
    return best


def prepared(forwarding, *, copies=1, design=32):
    network = Network(("s1", "s2", "t"), (0, 1), (2, 2), (16, 32), (1, 3))
    specs = tuple(
        Demand(f"load|{i}", design, Flow((0, 1), (2,)), forwarding=declared(forwarding))
        for i in range(copies)
    )
    preparation = prepare(network, demands={"load": specs}, units=UnitsSettings(1))
    return preparation, preparation.rosters["load"]


def verify(topology, demand, native, expected, count, design, cheap, wide):
    fractional, maximum, working, vector, maximum_offer = expected
    plan = native.plan
    assert plan.max_fractional_bandwidth_per_tunnel == fractional
    assert plan.max_bandwidth_per_tunnel == maximum
    assert plan.planned_bandwidth_per_tunnel == working
    assert plan.tunnels_per_head == count
    assert plan.total_reserved_bandwidth == 0
    assert plan.total_planned_bandwidth == count * working
    assert plan.total_tunnel_cost == vector[0] + 3 * vector[1]
    penalty = sum(
        ((1 << 32) * (baseline - available + slot * working)) // baseline
        for baseline, available, copies in (
            (16, cheap, vector[0]),
            (32, wide, vector[1]),
        )
        for slot in range(1, copies + 1)
    )
    assert plan.headroom_penalty == penalty
    assert plan.max_lossless_offer == maximum_offer
    assert plan.insufficient_resolution is (maximum == 0 and cheap + wide > 0)
    (head,) = native.program.sources
    assert head >= len(topology.node_names)
    assert plan.design_by_head == ((head, design),)
    assert plan.heads_with_capacity == ((head,) if cheap + wide else ())
    assert demand.pool.physical_sources == ("s1", "s2")
    assert demand.pool.synthetic_ingress_cost == 1
    assert native.delivered == min(design, maximum_offer)
    assert native.unadmitted == design - native.delivered
    assert native.admitted == native.delivered
    assert native.source_drops == 0 and native.edge_drops == []
    assert native.total_cost is None and native.marginal_cost_curve is None
    assert native.min_cut is None
    assert len(native.program.tunnels) == count
    assert [tunnel.entry_id for tunnel in native.program.tunnels] == list(range(count))
    assert all(
        tunnel.planned_bandwidth == working and tunnel.reserved_bandwidth == 0
        for tunnel in native.program.tunnels
    )
    by_entry = {flow.entry_id: flow for flow in native.by_tunnel}
    actual_counts = [0, 0]
    actual_delivery = [0, 0]
    for tunnel in native.program.tunnels:
        assert tunnel.status == ngc.TunnelStatus.UP
        assert tunnel.requested_bandwidth == 0
        assert tunnel.weight == 1
        assert len(tunnel.edges) == 2
        ingress = topology.edge_refs[tunnel.edges[0]]
        assert isinstance(ingress, SyntheticIngress)
        group = ingress.source
        actual_counts[group] += 1
        assert tunnel.path_cost == (2 if group == 0 else 4)
        actual_delivery[group] += by_entry[tunnel.entry_id].delivered
        assert by_entry[tunnel.entry_id].assigned == by_entry[tunnel.entry_id].delivered
        assert by_entry[tunnel.entry_id].total_edge_drops == 0
    assert tuple(actual_counts) == vector
    flows = native.edge_flows
    named = {ref: int(flows[index]) for index, ref in enumerate(topology.edge_refs)}
    for index in range(2):
        ingress = SyntheticIngress(
            topology.pool_heads[demand.pool.head.owner, demand.pool._tail]
            - len(topology.node_names),
            index,
        )
        assert named[ingress] == actual_delivery[index]
        forward, reverse = topology.link_edges[index]
        assert int(flows[forward]) == actual_delivery[index]
        assert int(flows[reverse]) == 0
    assert actual_delivery[0] <= cheap and actual_delivery[1] <= wide
    assert sum(actual_delivery) == native.delivered
    assert not native.edge_reservations.any()


@pytest.mark.parametrize("mesh", [FIXED, UP_TO])
@pytest.mark.parametrize(
    "failed_node,failed_link,cheap,wide",
    [
        (None, None, 16, 32),
        ("s1", None, 0, 32),
        (None, "s2|t|0", 16, 0),
        (None, "s1|t|0", 0, 32),
    ],
)
def test_pool_counts_fraction_floor_working_size_costs_and_failures(
    mesh, failed_node, failed_link, cheap, wide
):
    context, demands = prepared(mesh)
    topology = context._topology
    case = physical_case(
        context,
        nodes=() if failed_node is None else (failed_node,),
        links=() if failed_link is None else (failed_link,),
    )
    (job,) = resolve_cases(topology, (case,))
    mask = _intersect_exclusions(topology, job.nodes, job.edges)
    if mesh == FIXED:
        count, expected = 16, integer_oracle(16, cheap, wide, 32)
    else:
        count, expected = up_to_oracle(256, cheap, wide, 32)
    ledger, owners = policy_roster(topology, demands._demands, mask)
    try:
        outputs = ngc.OutputOptions(
            program=True, edge_flows=True, edge_reservations=True, min_cut=True
        )
        (result,) = replace_matrix(ledger, owners, [32], outputs)
        result = physical_result(
            topology, result, mask, (0, 1), outputs, ledger, pooled=True
        )
        verify(topology, demands._demands[0], result, expected, count, 32, cheap, wide)
        if not failed_node and not failed_link and count == 16:
            assert expected[:3] == (Fraction(32, 11), 2, 2)
            assert expected[3] == (8, 8)
    finally:
        remove_policies(owners)
    assert not ledger.carried().any() and not ledger.reserved().any()


def test_up_to_finite_design_changes_working_route_and_keeps_its_maximum():
    context, demands = prepared(UP_TO, design=16)
    result = PlacementQuery(demands.name).run(
        context,
        workers=1,
        outputs=Outputs(
            forwarding=True,
            edge_flows=True,
            edge_reservations=True,
            by_tunnel=True,
            cost_distribution=True,
            plan=True,
        ),
    )
    count, expected = up_to_oracle(256, 16, 32, 16)
    plan = result.outputs.plan[0, 0]
    assert (
        (
            plan.max_fractional_bandwidth_per_tunnel,
            plan.max_bandwidth_per_tunnel,
            plan.planned_bandwidth_per_tunnel,
        )
        == expected[:3]
        == (Fraction(32), 32, 16)
    )
    assert plan.tunnels_per_head == count == 1
    assert plan.max_lossless_offer == expected[4]
    assert plan.total_tunnel_cost == 1
    assert plan.total_reserved_bandwidth == 0
    assert result.delivered.tolist() == [[16]]
    (flow,) = result.outputs.by_tunnel[0, 0]
    assert (flow.assigned, flow.delivered, flow.total_edge_drops) == (16, 16, 0)
    (tunnel,) = result.outputs.forwarding[0].programs[0].tunnels
    assert isinstance(tunnel.hops[0], SyntheticIngress) and tunnel.hops[0].source == 0
    assert result.outputs.edge_flows.links.tolist() == [[[[16, 0], [0, 0]]]]
    assert result.outputs.edge_flows.ingress.tolist() == [[[16, 0]]]
    assert not result.outputs.edge_reservations.links.any()
    assert [
        (bin.cost, bin.physical_path_cost, bin.delivered_units)
        for bin in result.outputs.cost_distribution[0, 0].bins
    ] == [(2, 1, 16)]


@pytest.mark.parametrize(
    "mesh,first,second",
    [
        (FIXED, (16, 16), (0, 16)),
        (UP_TO, (0, 32), (16, 0)),
    ],
)
def test_multiple_pools_compete_on_one_physical_ledger(mesh, first, second):
    config = Network(("s1", "s2", "t"), (0, 1), (2, 2), (16, 32), (1, 3))
    demands = (
        Demand("a", 32, Flow((0, 1), (2,)), forwarding=mesh),
        Demand(
            "b",
            32,
            Flow((0, 1), (2,)),
            forwarding=replace(mesh, name="later"),
            priority=1,
        ),
    )
    context = prepare(config, demands={"load": demands}, units=UnitsSettings(1))
    value = PlacementQuery("load").run(
        context,
        workers=1,
        outputs=Outputs(edge_flows=True, loads=True),
    )
    assert value.delivered.tolist() == [[32, 16]]
    assert value.outputs.edge_flows.links[0, :, :, 0].tolist() == [
        list(first),
        list(second),
    ]
    assert value.outputs.loads[0, :, 0].tolist() == [16, 32]
    assert [ref.owner for ref in value.ingress] == [0, 0, 1, 1]
