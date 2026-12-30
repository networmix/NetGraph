"""Convert native case readings to immutable public placement values."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING

import netgraph_core as ngc
import numpy as np
from numpy.typing import NDArray

from ngraph._errors import _PlacementCostRefusal, _PlacementDelayRefusal
from ngraph.analysis.delays import (
    _INSTALLED_DELAY_REASON,
    _DelayGroups,
    _DelayRange,
    _DelayRefusal,
    _GroupReading,
    _project_delay,
)
from ngraph.analysis.demands import _leaf_expansions
from ngraph.analysis.flow_results import (
    CallValues,
    DeadCap,
    EdgeAmount,
    EdgeValues,
    OutputValues,
    PairPlan,
    PlacementAnalysis,
    Program,
    SourceFlow,
    Tunnel,
    TunnelFlow,
    TunnelPlan,
    Unavailable,
    _tunnel_status,
)
from ngraph.analysis.topology import _Egress
from ngraph.model._typed_network import DirectedLink, SyntheticIngress, _read_only
from ngraph.model.demand import WCMPController
from ngraph.results import PoolHead, Termination
from ngraph.utils.values import as_fraction

if TYPE_CHECKING:
    from netlab_model import DeliveredByPathDelay, ForwardingFailure

    from ngraph.analysis.meshes import MeshDelivery, WholeDelivery
    from ngraph.analysis.placement import Forwarding
    from ngraph.analysis.topology import _Topology
    from ngraph.results import ResolvedDemand


@dataclass(frozen=True)
class _Draw:
    requested: int
    admitted: int
    termination: int
    native: ngc.PlacementResult | None
    delivery: (
        ngc.ForwardingDelivery | ngc.PlacementResult | MeshDelivery | WholeDelivery
    )
    unassigned: int
    demand: ResolvedDemand
    program: ngc.ForwardingProgram | None = None
    snapshot: NDArray[np.int64] | None = None
    mesh_plan: TunnelPlan | None = None
    mesh_reservations: NDArray[np.int64] | None = None
    mesh_program: Program | None = None
    shortest_costs: dict[int, int | None] | None = None
    terminal_cost: bool = False
    laid: bool = False
    """The row used paths computed for a forecast, which report no cost of their own."""


@dataclass(frozen=True)
class _Evaluation:
    topology: _Topology
    mask: ngc.Eligibility
    residual: NDArray[np.int64]
    rows: tuple[_Draw, ...]
    forwarding: Forwarding | None = None
    failure: ForwardingFailure | None = None
    delivery_capacities: NDArray[np.int64] | None = None
    dead_caps: tuple[DeadCap, ...] | None = None


def _node(topology, value):
    if value < len(topology.node_names):
        return topology._public_nodes[value]
    return PoolHead(
        next(owner for (owner, _), head in topology.pool_heads.items() if head == value)
    )


def _program(topology, program, *, by_set=False):
    def node(value):
        return _node(topology, value)

    def destination(value):
        if value is None:
            return None
        return topology._public_nodes[topology._physical_tail.get(value, value)]

    slots: dict[tuple[int, int], int] = {}

    def local_index(tunnel):
        if not by_set:
            return tunnel.local_index
        key = tunnel.head, tunnel.destination
        i = slots.get(key, 0)
        slots[key] = i + 1
        return i

    return Program._create(
        tuple(node(value) for value in program.sources),
        tuple(destination(tail) for tail in program.destinations),
        tuple((node(head), weight) for head, weight in program.source_weights)
        if program.source_weights is not None
        else None,
        tuple(
            Tunnel(
                tunnel.entry_id,
                node(tunnel.head),
                destination(tunnel.destination),
                local_index(tunnel),
                None
                if tunnel.edges is None
                else tuple(
                    ref
                    for edge in tunnel.edges
                    if not isinstance(ref := topology.edge_refs[edge], _Egress)
                ),
                (
                    tunnel.path_cost
                    - int(tunnel.destination in topology._physical_tail)
                    if tunnel.path_cost is not None
                    else None
                ),
                tunnel.weight,
                _tunnel_status(tunnel.status),
                tunnel.requested_bandwidth,
                tunnel.reserved_bandwidth,
                tunnel.planned_bandwidth,
            )
            for tunnel in program.tunnels
        ),
    )


def synthetic_cost(topology, program):
    """What the edges of a program that are no links of the network add to its cost."""
    costs = topology.graph.edge_costs()
    return sum(
        int(costs[edge])
        for tunnel in program.tunnels
        for edge in tunnel.edges or ()
        if not isinstance(topology.edge_refs[edge], DirectedLink)
    )


def _plan(topology, plan, spec, demand, program):
    """The plan of one LSP set for `demand`, without the synthetic cost of `program`."""
    total = plan.total_tunnel_cost
    if total is not None and program is not None:
        total -= synthetic_cost(topology, program)
    # Core leaves out a head that cannot reach the tail.
    (head,) = plan.by_head or (None,)
    count = spec.config.routing.tunnel_count
    pair = PairPlan(
        _node(topology, spec.head),
        topology._public_nodes[spec.tail],
        demand,
        head.tunnel_count if head else 1 if count.up_to else count.per_head,
        head.tunnels_up if head else 0,
        head.bandwidth if head else 0,
    )
    return TunnelPlan(
        demand,
        (pair,),
        plan.total_reserved_bandwidth,
        plan.total_planned_bandwidth,
        total,
        plan.headroom_penalty,
        plan.max_lossless_offer,
    )


def _cells(shape: tuple[int, ...]) -> NDArray[np.object_]:
    result = np.empty(shape, dtype=object)
    result.fill(Unavailable("failed"))
    return result


def _placement_cost_distribution(topology, mask, draw, shortest, case, expansion):
    from ngraph.analysis.costs import path_cost_report

    delivered = draw.delivery
    pooled = draw.demand.pool is not None
    if not delivered.delivered:
        return path_cost_report({}, pooled=pooled)
    routing = draw.demand.config.routing
    label = draw.demand.base_id
    if expansion is not None:
        label = f"{label}[{expansion}]"
    owner = f"demand {label!r}"
    bins: dict[int, int] = {}
    if isinstance(routing, ngc.ShortestPaths):
        costs = draw.shortest_costs
        if costs is None:
            targets = draw.demand._native_endpoints[1]
            key = targets, draw.demand._restrictions
            if key not in shortest:
                shortest[key] = ngc.spf(
                    topology.graph,
                    targets,
                    ngc.SpfOptions(ngc.Direction.REVERSE, eligibility=mask),
                ).costs
            costs = shortest[key]
        assert costs is not None and delivered.by_source is not None
        for source in delivered.by_source:
            if not source.delivered:
                continue
            value = (
                costs[source.source]
                if isinstance(costs, np.ndarray)
                else costs.get(source.source)
            )
            if value is None or value == ngc.UNREACHABLE:
                raise _PlacementCostRefusal(
                    case,
                    f"{owner}: shortest-path DAG does not give one actual cost per delivering source",
                )
            cost = int(value)
            bins[cost] = bins.get(cost, 0) + source.delivered
    else:
        if draw.mesh_program is not None:
            by_entry = {t.entry_id: t.path_cost for t in draw.mesh_program.tunnels}
            terminal = 0
        else:
            program = None if draw.native is None else draw.native.program
            by_entry = (
                {t.entry_id: t.path_cost for t in program.tunnels}
                if program is not None
                else {}
            )
            terminal = int(draw.terminal_cost)
        for tunnel in delivered.by_tunnel:
            cost = by_entry.get(tunnel.entry_id)
            if tunnel.delivered and cost is not None:
                cost -= terminal
                bins[cost] = bins.get(cost, 0) + tunnel.delivered
    if sum(bins.values()) != delivered.delivered:
        forwarding = (
            "pinned DAG forwarding" if isinstance(routing, ngc.Pinned) else "forwarding"
        )
        raise _PlacementCostRefusal(
            case,
            f"{owner}: {forwarding} does not expose final path attribution for all delivered traffic",
        )
    return path_cost_report(bins, pooled=pooled)


def _publish(
    work,
    workers,
    flags,
    cases,
    values,
    replay=False,
    *,
    delay_groups: _DelayGroups | None = None,
):
    """Assemble row and scope axes without retaining row loads in load-only output."""
    c, r = len(cases), len(work.reference)
    links = len(work.prepared.network.link_source)
    ingress = tuple(
        sorted(
            (
                ref
                for ref in work.roster._topology.edge_refs
                if isinstance(ref, SyntheticIngress)
            ),
            key=lambda edge: (
                edge.owner,
                edge.source,
                -1 if edge.tail is None else edge.tail,
            ),
        )
    )
    scope_of = work.scope_of
    expansions = (
        tuple(_leaf_expansions(work.roster.leaves))
        if flags.cost_distribution or flags.delay_distribution
        else ()
    )
    shape = (c, r)
    amounts = np.zeros((5, *shape), dtype=np.int64)
    offered = np.tile(np.array(work.reference, dtype=np.int64), (c, 1))
    path_refused = np.zeros(shape, dtype=np.int64)
    termination = np.full(shape, Termination.NOT_RUN, dtype=np.int8)
    dead_caps = _cells((c,))
    scope = (
        np.zeros((c, len(work.scopes), links, 2), dtype=np.int64)
        if flags.loads
        else None
    )
    scope_by_row = scope if len(work.scopes) != 1 else None
    case_residual = np.zeros((c, links, 2), dtype=np.int64) if flags.residual else None
    edges = {
        name: (
            np.zeros((c, r, links, 2), dtype=np.int64),
            np.zeros((c, r, len(ingress)), dtype=np.int64)
            if name != "residual" and ingress
            else None,
        )
        for name in ("edge_flows", "residual", "edge_reservations")
        if getattr(flags, name)
    }
    cells = {
        name: _cells(shape)
        for name in (
            "drops_by_edge",
            "min_cut",
            "saturated_boundary_edges",
            "by_source",
            "by_tunnel",
            "plan",
            "cost",
            "cost_distribution",
            "delay_distribution",
        )
        if getattr(flags, name)
    }
    calls = np.zeros((4, *shape), dtype=np.int64) if flags.calls else None
    call_flags = np.zeros((3, *shape), dtype=np.bool_) if flags.calls else None
    call_drops = _cells(shape) if flags.calls else None
    failures = {}
    captured = [Unavailable("failed")] * c
    delay_within: list[tuple[_GroupReading, ...] | None] | None = None
    if delay_groups is not None:
        delay_within = [None for _ in range(c)]
    delay_column = work.prepared.network.link_delay
    na = Unavailable("inapplicable")

    def read_delay(topology, leaf, draw, *, bound=None):
        assert delay_column is not None
        if replay:
            return _DelayRefusal("not-covered", _INSTALLED_DELAY_REASON)
        if isinstance(leaf.forwarding.routing, WCMPController):
            return _DelayRefusal(
                "not-covered", "WCMP controller tables are not covered"
            )
        return _project_delay(topology, delay_column, draw, bound=bound)

    def publish_case(i, value):
        if value.failure is not None:
            failures[i] = value.failure
            return
        topology = value.topology
        graph = topology.graph
        captured[i] = value.forwarding or na
        dead_caps[i] = na if value.dead_caps is None else value.dead_caps
        refs = topology.edge_refs
        if case_residual is not None:
            case_residual[i] = np.where(value.mask.edge_allowed(), value.residual, 0)[
                topology.link_edges
            ]
        ij = tuple(topology._edge_id_by_ref[edge] for edge in ingress)
        boundary_mask = None
        if flags.saturated_boundary_edges:
            delivery_capacities = value.delivery_capacities
            if delivery_capacities is None:
                delivery_capacities = graph.edge_capacity_units()
            boundary_mask = ngc.Eligibility.intersect(
                value.mask,
                graph.eligibility(
                    excluded_edges=(
                        *ij,
                        *topology._egress_edges.values(),
                        *np.flatnonzero(delivery_capacities == 0).tolist(),
                    )
                ),
            )
        if scope is not None and scope_by_row is None:
            # The case ledger has already subtracted every carried flow.
            # With one scope there is nothing to attribute to individual rows.
            initial = value.delivery_capacities
            if initial is None:
                initial = graph.edge_capacity_units()
            scope[i, 0] = (initial - value.residual)[topology.link_edges]
        leaf_masks = {((), ()): value.mask}
        boundary_masks = {((), ()): boundary_mask}
        shortest = {} if flags.cost_distribution else None
        groups: list[_GroupReading] | None = None
        if delay_groups is not None:
            groups = [0 for _ in range(delay_groups.count)]
        for j, draw in enumerate(value.rows):
            at = i, j
            restrictions = draw.demand._restrictions
            if restrictions not in leaf_masks and (
                flags.residual or flags.cost_distribution or boundary_mask is not None
            ):
                leaf_masks[restrictions] = topology._routing_mask(
                    value.mask, *restrictions
                )
                if boundary_mask is not None:
                    boundary_masks[restrictions] = ngc.Eligibility.intersect(
                        leaf_masks[restrictions], boundary_mask
                    )
            result, native = draw.delivery, draw.native
            if native is not None and draw.admitted < draw.requested:
                path_refused[at] = native.call_path_refused
            source_drops = result.source_drops + draw.unassigned
            dropped = tuple(
                EdgeAmount(ref, units)
                for edge, units in result.edge_drops
                if not isinstance(ref := refs[edge], _Egress)
            )
            if not replay:
                offered[at] = draw.requested
            amounts[:, i, j] = (
                draw.requested,
                draw.admitted,
                result.delivered,
                source_drops,
                sum(amount.units for amount in dropped),
            )
            termination[at] = draw.termination
            alloc = None
            costed = flags.cost and (replay or draw.laid)
            if scope_by_row is not None or flags.edge_flows or costed:
                alloc = result.edge_flows
                if not isinstance(result, ngc.PlacementResult):
                    alloc = np.zeros(graph.num_edges(), dtype=np.int64)
                    for edge, units in result.edge_flows:
                        alloc[edge] = units
                assert isinstance(alloc, np.ndarray)
                if scope_by_row is not None:
                    scope_by_row[i, scope_of[j]] += alloc[topology.link_edges]
            residual = (
                draw.snapshot
                if draw.snapshot is not None
                else (
                    value.residual
                    if native is None or native.residual is None
                    else native.residual
                )
            )
            for name, (physical, synthetic) in edges.items():
                if name == "edge_flows":
                    units = alloc
                elif name == "residual":
                    units = np.where(
                        leaf_masks[restrictions].edge_allowed(), residual, 0
                    )
                else:
                    units = (
                        draw.mesh_reservations
                        if native is None
                        else native.edge_reservations
                    )
                if units is not None:
                    physical[at] = units[topology.link_edges]
                    if synthetic is not None:
                        synthetic[at] = units[list(ij)]
            for name, grid in cells.items():
                reading = na
                if name == "drops_by_edge":
                    reading = dropped
                elif (
                    name == "min_cut"
                    and native is not None
                    and native.min_cut is not None
                ):
                    reading = tuple(
                        refs[edge]
                        for edge in native.min_cut
                        if isinstance(refs[edge], DirectedLink)
                    )
                elif name == "saturated_boundary_edges":
                    ledger = ngc.FlowLedger(graph, residual)
                    reading = tuple(
                        refs[edge]
                        for edge in ledger.saturated_boundary_edges(
                            tuple(
                                topology.node_id_by_name[source]
                                for source in draw.demand.endpoints.sources
                            ),
                            boundary_masks[restrictions],
                        )
                    )
                elif name == "by_source" and result.by_source is not None:
                    if (
                        not replay
                        and native is not None
                        and work.roster.leaves[j].forwarding.admission == "controlled"
                        and (
                            draw.demand.pool is not None
                            or any(
                                t.head >= len(topology.node_names)
                                for t in result.by_tunnel
                            )
                        )
                    ):
                        # An optimized mesh's placement reports its logical
                        # head. Native replay retains physical source attribution.
                        heads: dict[PoolHead, int] = {}
                        if draw.demand.pool is not None:
                            heads[draw.demand.pool.head] = 0
                        for tunnel in result.by_tunnel:
                            head = _node(topology, tunnel.head)
                            if isinstance(head, PoolHead):
                                heads[head] = heads.get(head, 0) + int(tunnel.assigned)
                        reading = tuple(
                            SourceFlow(head, None, units, units, 0, 0)
                            for head, units in heads.items()
                        )
                    else:
                        reading = tuple(
                            SourceFlow(
                                _node(topology, row.source),
                                row.offered,
                                row.admitted,
                                row.delivered,
                                row.source_drops,
                                row.total_edge_drops,
                            )
                            for row in result.by_source
                        )
                elif name == "by_tunnel":
                    blackholes = set()
                    if (
                        draw.program is not None
                        and value.delivery_capacities is not None
                    ):
                        caps = value.delivery_capacities
                        blackholes = {
                            tunnel.entry_id
                            for tunnel in draw.program.tunnels
                            if tunnel.edges is not None
                            and any(not caps[edge] for edge in tunnel.edges)
                        }
                    reading = tuple(
                        TunnelFlow(
                            row.entry_id,
                            _node(topology, row.head),
                            "blackholed"
                            if row.entry_id in blackholes
                            and row.status in (ngc.TunnelStatus.UP, "up")
                            else _tunnel_status(row.status),
                            row.assigned,
                            row.delivered,
                            row.total_edge_drops,
                        )
                        for row in result.by_tunnel
                    )
                elif name == "plan" and draw.mesh_plan is not None:
                    reading = draw.mesh_plan
                elif (
                    name == "cost"
                    and native is not None
                    and native.total_cost is not None
                ):
                    reading = native.total_cost - (
                        native.delivered if draw.terminal_cost else 0
                    )
                elif name == "cost" and costed and alloc is not None:
                    declaration = work.roster.leaves[j].forwarding
                    from ngraph.model.demand import (
                        CentralizedTE,
                        ForwardingModel,
                        ShortestPaths,
                    )

                    if isinstance(declaration, ForwardingModel) and (
                        isinstance(declaration.routing, CentralizedTE)
                        or isinstance(declaration.routing, ShortestPaths)
                        and declaration.routing.allocation == "optimized"
                    ):
                        reading = sum(
                            int(a) * int(b)
                            for a, b in zip(
                                alloc, topology._reported_costs, strict=True
                            )
                        )
                elif name == "cost_distribution":
                    reading = _placement_cost_distribution(
                        topology,
                        leaf_masks[restrictions],
                        draw,
                        shortest,
                        i,
                        expansions[j] if work.roster.leaves[j].branch else None,
                    )
                elif name == "delay_distribution":
                    leaf = work.roster.leaves[j]
                    reading = read_delay(topology, leaf, draw)
                    if isinstance(reading, _DelayRefusal):
                        label = (
                            f"{leaf.demand}[{expansions[j]}]"
                            if leaf.branch
                            else leaf.demand
                        )
                        raise _PlacementDelayRefusal(
                            i, label, reading.kind, reading.detail
                        )
                grid[at] = reading
            if groups is not None:
                assert delay_groups is not None
                leaf = work.roster.leaves[j]
                for group, demand, limit in delay_groups.memberships.get(
                    leaf.demand, ()
                ):
                    count = groups[group]
                    if not isinstance(count, int) and isinstance(
                        count[1], _DelayRefusal
                    ):
                        continue
                    histogram = cells.get("delay_distribution")
                    if histogram is not None:
                        distribution: DeliveredByPathDelay = histogram[at]
                        within = sum(
                            entry.delivered_units
                            for entry in distribution.bins
                            if entry.delay <= limit
                        )
                    else:
                        within = read_delay(topology, leaf, draw, bound=limit)
                    if isinstance(within, _DelayRefusal):
                        groups[group] = (demand, within)
                    elif isinstance(count, int):
                        if isinstance(within, _DelayRange):
                            groups[group] = (
                                demand,
                                _DelayRange(
                                    count + within.lower,
                                    count + within.upper,
                                    within.detail,
                                ),
                            )
                        else:
                            assert isinstance(within, int)
                            groups[group] = count + within
                    else:
                        first, reading = count
                        assert isinstance(reading, _DelayRange)
                        if isinstance(within, _DelayRange):
                            lo, hi = within.lower, within.upper
                        else:
                            assert isinstance(within, int)
                            lo = hi = within
                        groups[group] = (
                            first,
                            _DelayRange(
                                reading.lower + lo, reading.upper + hi, reading.detail
                            ),
                        )
            if calls is not None and call_drops is not None and call_flags is not None:
                calls[:, i, j] = (
                    result.delivered,
                    draw.requested - result.delivered,
                    result.delivered,
                    source_drops,
                )
                call_drops[at] = dropped
                if native is not None:
                    call_flags[:, i, j] = (
                        native.routes_changed,
                        native.weights_changed,
                        native.reservations_changed,
                    )

        if delay_within is not None and groups is not None:
            delay_within[i] = tuple(groups)

    for i, value in values:
        publish_case(i, value)
        del value
    arrays = {
        name: EdgeValues(_read_only(a), None if b is None else _read_only(b))
        for name, (a, b) in edges.items()
    }
    output = OutputValues(
        edge_flows=arrays.get("edge_flows"),
        residual=arrays.get("residual"),
        edge_reservations=arrays.get("edge_reservations"),
        **{name: _readonly_cells(grid) for name, grid in cells.items()},
        loads=None if scope is None else _read_only(scope.sum(axis=1)),
        scope_loads=None if scope is None else _read_only(scope),
        forwarding=tuple(captured) if flags.forwarding else None,
        calls=None
        if calls is None or call_drops is None or call_flags is None
        else CallValues(
            _read_only(calls[0]),
            _read_only(calls[1]),
            _read_only(calls[2]),
            _read_only(calls[3]),
            _readonly_cells(call_drops),
            _read_only(call_flags[0]),
            _read_only(call_flags[1]),
            _read_only(call_flags[2]),
        ),
    )
    return PlacementAnalysis(
        q=work.prepared.q,
        cases=cases,
        workers=workers,
        rows=work.roster.leaves,
        failed=_read_only(np.array([i in failures for i in range(c)], dtype=np.bool_)),
        failures=MappingProxyType(failures),
        admission=tuple(
            "none" if replay else row.forwarding.admission for row in work.roster.leaves
        ),
        requested=_read_only(amounts[0]),
        admitted=_read_only(amounts[1]),
        delivered=_read_only(amounts[2]),
        source_drops=_read_only(amounts[3]),
        edge_drops=_read_only(amounts[4]),
        termination=_read_only(termination),
        ingress=ingress,
        outputs=output,
        scale=as_fraction(work.scale),
        reference=_read_only(np.array(work.reference, dtype=np.int64)),
        accounting=work.accounting,
        dead_caps=_readonly_cells(dead_caps),
        _case_residual=None if case_residual is None else _read_only(case_residual),
        priorities=work.priorities,
        scopes=work.scopes,
        scope_of=_read_only(np.array(scope_of, dtype=np.int64)),
        _prepared=work.prepared,
        _path_refused=_read_only(path_refused),
        _offered=_read_only(offered),
        _delay_within=None if delay_within is None else tuple(delay_within),
    )


def _readonly_cells(grid):
    grid.setflags(write=False)
    view = grid.view()
    view.setflags(write=False)
    return view
