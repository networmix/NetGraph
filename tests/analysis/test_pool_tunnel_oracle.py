"""Independent two-route integer-slot oracles for lossless TE pools."""

from dataclasses import replace

import netgraph_core as ngc
import pytest

from ngraph import CentralizedTE, Flow, Mesh, Outputs
from ngraph.analysis.cases import resolve_cases
from ngraph.analysis.placement import (
    PlacementQuery,
    policy_roster,
    remove_policies,
)
from ngraph.analysis.topology import _intersect_exclusions
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network, SyntheticIngress
from ngraph.model.demand import Demand
from tests.controller.helpers import physical_case
from tests.forwarding_inputs import declared
from tests.placement_fixture import replace_matrix
from tests.prepared import prepare

FIXED = Mesh("fixed", 16, CentralizedTE("optimized", prefer_headroom=True))
UP_TO = Mesh("up-to", 256, CentralizedTE("optimized", prefer_headroom=True), up_to=True)


def layout(count, cheap, wide, design):
    """Lay LSPs one by one on h-s1-t (cost 2, 16 units) or h-s2-t (cost 4, 32 units).

    Return the planned units and the route of every LSP, None for those without one, and
    the price of headroom, which is not weighed because the costs differ.
    """
    left, planned, routes, penalty = [cheap, wide], [], [], 0
    for index in range(count):
        share = design // count + (index < design % count)
        units = min(share, max(left))
        route = next((i for i in range(2) if units and left[i] >= units), None)
        planned.append(units)
        routes.append(route)
        if route is not None:
            left[route] -= units
            capacity = (16, 32)[route]
            penalty += (1 << 32) * (capacity - left[route]) // capacity
    return planned, routes, penalty


def lossless(routes, cheap, wide):
    """The largest offer that equal shares over the LSPs with a route carry whole."""
    up = [route for route in routes if route is not None]
    maximum = 0
    for offer in range(cheap + wide + 1) if up else ():
        carried = [0, 0]
        for index, route in enumerate(up):
            carried[route] += offer // len(up) + (index < offer % len(up))
        if carried[0] <= cheap and carried[1] <= wide:
            maximum = offer
    return maximum


def oracle(mesh, cheap, wide, design):
    if not mesh.up_to:
        return layout(mesh.count, cheap, wide, design)
    tried = []
    for count in range(1, mesh.count + 1):
        tried.append(layout(count, cheap, wide, design))
        if sum(tried[-1][0]) == design:
            break
    return max(tried, key=lambda row: sum(row[0]))  # the first of equal ones


def prepared(forwarding, *, copies=1, design=32):
    network = Network(("s1", "s2", "t"), (0, 1), (2, 2), (16, 32), (1, 3))
    specs = tuple(
        Demand(f"load|{i}", design, Flow((0, 1), (2,)), forwarding=declared(forwarding))
        for i in range(copies)
    )
    preparation = prepare(network, demands={"load": specs}, units=UnitsSettings(1))
    return preparation, preparation.rosters["load"]


def verify(topology, demand, native, expected, design, cheap, wide):
    planned, routes, penalty = expected
    count, up = len(routes), sum(route is not None for route in routes)
    maximum_offer = lossless(routes, cheap, wide)
    plan = native.plan
    (pair,) = plan.by_head
    assert (pair.design_demand, pair.tunnel_count, pair.tunnels_up, pair.bandwidth) == (
        design,
        count,
        up,
        sum(planned),
    )
    assert plan.total_reserved_bandwidth == 0
    assert plan.total_planned_bandwidth == sum(planned)
    # Core counts the one-unit ingress hop of each tunnel as well.
    assert plan.total_tunnel_cost == 2 * routes.count(0) + 4 * routes.count(1)
    assert plan.headroom_penalty == penalty
    assert plan.max_lossless_offer == maximum_offer
    (head,) = native.program.sources
    assert head >= len(topology.node_names)
    assert pair.head == head
    assert demand.pool.physical_sources == ("s1", "s2")
    assert native.delivered == min(design, maximum_offer)
    assert native.unadmitted == design - native.delivered
    assert native.admitted == native.delivered
    assert native.source_drops == 0 and native.edge_drops == []
    assert native.total_cost is None and native.marginal_cost_curve is None
    assert native.min_cut is None
    assert len(native.program.tunnels) == count
    assert [tunnel.entry_id for tunnel in native.program.tunnels] == list(range(count))
    assert [tunnel.planned_bandwidth for tunnel in native.program.tunnels] == planned
    assert not any(tunnel.reserved_bandwidth for tunnel in native.program.tunnels)
    by_entry = {flow.entry_id: flow for flow in native.by_tunnel}
    actual_delivery = [0, 0]
    for tunnel, route in zip(native.program.tunnels, routes, strict=True):
        if route is None:
            assert tunnel.status == ngc.TunnelStatus.INSUFFICIENT_BANDWIDTH
            continue
        assert tunnel.status == ngc.TunnelStatus.UP
        assert tunnel.requested_bandwidth == 0
        assert tunnel.weight == 1
        assert len(tunnel.edges) == 2
        ingress = topology.edge_refs[tunnel.edges[0]]
        assert isinstance(ingress, SyntheticIngress)
        group = ingress.source
        assert group == route
        assert tunnel.path_cost == (2 if group == 0 else 4)
        actual_delivery[group] += by_entry[tunnel.entry_id].delivered
        assert by_entry[tunnel.entry_id].assigned == by_entry[tunnel.entry_id].delivered
        assert by_entry[tunnel.entry_id].total_edge_drops == 0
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
def test_pool_layout_costs_and_failures(mesh, failed_node, failed_link, cheap, wide):
    context, demands = prepared(mesh)
    topology = context._topology
    case = physical_case(
        context,
        nodes=() if failed_node is None else (failed_node,),
        links=() if failed_link is None else (failed_link,),
    )
    (job,) = resolve_cases(topology, (case,))
    mask = _intersect_exclusions(topology, job.nodes, job.edges)
    # The LSPs are laid for what the two links have room for.
    expected = oracle(mesh, cheap, wide, min(32, cheap + wide))
    ledger, owners = policy_roster(topology, demands._demands, mask)
    try:
        outputs = ngc.OutputOptions(
            program=True, edge_flows=True, edge_reservations=True, min_cut=True
        )
        (result,) = replace_matrix(ledger, owners, [32], outputs)
        verify(topology, demands._demands[0], result, expected, 32, cheap, wide)
        if not failed_node and not failed_link and mesh == FIXED:
            assert expected[:2] == ([2] * 16, [0] * 8 + [1] * 8)
    finally:
        remove_policies(owners)
    assert not ledger.carried().any() and not ledger.reserved().any()


def test_up_to_lays_one_lsp_where_the_whole_demand_fits():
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
    assert oracle(UP_TO, 16, 32, 16)[:2] == ([16], [0])
    plan = result.outputs.plan[0, 0]
    (pair,) = plan.pairs
    assert (pair.tunnel_count, pair.tunnels_up, pair.bandwidth) == (1, 1, 16)
    assert plan.max_lossless_offer == lossless([0], 16, 32)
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
