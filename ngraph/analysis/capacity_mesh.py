"""Evaluate one combined claim over its concrete mesh sets."""

from collections import defaultdict
from types import MappingProxyType, SimpleNamespace

import numpy as np
from netlab_model import DeliveredByPathCost, PathCostBin

from ngraph.analysis.flow_results import Outputs
from ngraph.analysis.meshes import place
from ngraph.analysis.outputs import physical_result
from ngraph.analysis.placement import _address, _as_replay, remove_policies
from ngraph.model._typed_network import SyntheticIngress
from ngraph.results import Termination, _CapacityRow


def combined_mesh(
    topology,
    pair,
    mesh,
    ends,
    index,
    options,
    pool,
    *,
    case_mask,
    marks=None,
    marked_nodes=(),
):
    graph = topology.graph
    mask = options.eligibility
    free = graph.edge_capacity_units()
    sources = topology.native_nodes(pair.sources)
    targets = topology.native_nodes(pair.destinations)
    offer = options.offer
    design = options.design_demand
    if offer is None:
        # Traffic from a physical source must cross one eligible direction.
        # This finite ask does not alter the program's unbounded design.
        asked = sum(
            int(free[edge])
            for edge, source in enumerate(graph.edge_sources())
            if source in sources and mask.edge_allowed()[edge]
        )
    else:
        asked = offer
    if design is None:
        design = float("inf") if offer is None else offer
    row = SimpleNamespace(
        forwarding=mesh,
        flow=pair,
        demand=f"pair-{index:06d}",
        branch=(),
    )
    demand = SimpleNamespace(
        config=options.config,
        endpoints=ends,
        pool=pool,
        _native_endpoints=(
            sources
            if pool is None
            else (topology.pool_heads[(pool.head.owner, pool._tail)],),
            targets,
        ),
        _restrictions=(topology._barred_nodes(sources, targets), ()),
    )
    selected = options.outputs
    draws, programs, carried, _ = place(
        topology,
        (row,),
        (demand,),
        ((options.config, case_mask, None),),
        (asked,),
        _address,
        case_mask,
        free,
        free,
        selected,
        Outputs(plan=selected.program),
        lambda _, native, ask: _as_replay(topology, demand, native, ask),
        remove_policies,
        keep_holds=False,
        capacity_design=design,
        marks=marks,
        marked_nodes=marked_nodes,
    )
    (draw,), (program,) = draws, programs
    delivery = draw.delivery
    graph_costs = graph.edge_costs()
    physical_costs = {
        entry.entry_id: entry.path_cost
        - sum(
            int(graph_costs[topology._edge_id_by_ref[hop]])
            for hop in entry.hops
            if isinstance(hop, SyntheticIngress)
        )
        for entry in program.program.tunnels
        if entry.hops is not None
    }
    cost_map = {tunnel.entry_id: tunnel.path_cost for tunnel in program.program.tunnels}
    bins = defaultdict(int)
    for tunnel in delivery.by_tunnel:
        if tunnel.delivered:
            bins[cost_map[tunnel.entry_id], physical_costs[tunnel.entry_id]] += (
                tunnel.delivered
            )
    report = DeliveredByPathCost(
        "analysis_graph" if pool is not None else "physical_network",
        tuple(
            PathCostBin(cost, physical, volume)
            for (cost, physical), volume in sorted(bins.items())
        ),
    )
    drops = delivery.edge_drops
    values = SimpleNamespace(
        requested=float("inf") if offer is None else offer,
        offered=offer if mesh.admission == "none" else None,
        admitted=draw.admitted,
        delivered=delivery.delivered,
        source_drops=delivery.source_drops,
        edge_drops=drops,
        call_delivered=delivery.delivered,
        call_undelivered=float("inf") if offer is None else offer - delivery.delivered,
        delivery_delta=delivery.delivered,
        call_source_drops=delivery.source_drops,
        call_edge_drops=drops,
        termination=(
            Termination.EXHAUSTED
            if offer is None and draw.termination == Termination.COMPLETE
            else draw.termination
        ),
        routes_changed=bool(program.program.tunnels),
        weights_changed=bool(program.program.tunnels),
        reservations_changed=draw.mesh_reservations is not None,
        edge_flows=carried,
        edge_reservations=draw.mesh_reservations,
        residual=np.where(mask.edge_allowed(), free - carried, 0),
        min_cut=None,
        total_cost=None,
        by_source=delivery.by_source,
        by_tunnel=delivery.by_tunnel,
    )
    # The combined plan already uses physical costs. Keep it separate
    # so physical_result cannot subtract pool hops a second time.
    values.plan = None
    values = physical_result(
        topology, values, mask, sources, selected, pooled=pool is not None
    )
    return _CapacityRow(
        row.demand,
        ends,
        values,
        pool,
        report,
        MappingProxyType({}),
        topology,
        _mesh_install=program,
        _mesh_plan=draw.mesh_plan,
    )
