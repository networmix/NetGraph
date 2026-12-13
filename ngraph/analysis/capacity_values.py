"""Publish independent capacity evaluations in case and pair order."""

from types import MappingProxyType
from typing import Any

import numpy as np

from ngraph.analysis.flow_results import (
    CallValues,
    CapacityAnalysis,
    EdgeAmount,
    EdgeValues,
    OutputValues,
    SourceFlow,
    TunnelFlow,
    Unavailable,
    _tunnel_status,
)
from ngraph.analysis.placement_values import _node, _plan, _readonly_cells
from ngraph.analysis.topology import _Egress
from ngraph.model._typed_network import SyntheticIngress, _read_only
from ngraph.results import Termination, _SelfPair


def publish_capacity(
    prepared, query, cases, flags, computed, capture, *, forwardings=None
):
    pairs = tuple(query.pairs)
    shape = len(cases), len(pairs)
    physical = prepared._physical
    states = tuple(case.states["converged"] for case in computed.cases)
    topologies = [
        row._topology
        for state in states
        for row in state.rows
        if not isinstance(row, _SelfPair) and row._topology is not None
    ]
    ingress = tuple(
        sorted(
            {
                edge
                for topology in topologies
                for edge in topology.edge_refs
                if isinstance(edge, SyntheticIngress)
            },
            key=lambda edge: (
                edge.owner,
                edge.source,
                -1 if edge.tail is None else edge.tail,
            ),
        )
    )
    ingress_index = {edge: i for i, edge in enumerate(ingress)}
    amounts = np.zeros((5, *shape), dtype=np.int64)
    termination = np.full(shape, Termination.NOT_RUN, dtype=np.int8)
    failures = {}
    unavailable = Unavailable("inapplicable")
    failed = Unavailable("failed")
    cells = {}
    for name in (
        "drops_by_edge",
        "min_cut",
        "saturated_boundary_edges",
        "by_source",
        "by_tunnel",
        "plan",
        "cost",
        "cost_distribution",
    ):
        if getattr(flags, name):
            cells[name] = np.full(shape, failed, dtype=object)
    edges = {
        name: (
            np.zeros((*shape, len(physical.link_edges), 2), dtype=np.int64),
            np.zeros((*shape, len(ingress)), dtype=np.int64)
            if ingress and name != "residual"
            else None,
        )
        for name in ("edge_flows", "residual", "edge_reservations")
        if getattr(flags, name)
    }
    call_amounts = np.zeros((4, *shape), dtype=np.int64) if flags.calls else None
    call_changes = np.zeros((3, *shape), dtype=np.bool_) if flags.calls else None
    call_drops = np.full(shape, failed, dtype=object) if flags.calls else None
    for c, state in enumerate(states):
        rows = state.rows
        failure = state.failure
        if failure is not None:
            failures[c] = failure
            if capture is not None:
                capture(c, (), failure)
            continue
        if capture is not None:
            capture(c, rows, None)
        for r, row in enumerate(rows):
            at = c, r
            if isinstance(row, _SelfPair):
                for grid in cells.values():
                    grid[at] = unavailable
                if call_drops is not None:
                    call_drops[at] = unavailable
                continue
            topology = row._topology or physical
            values = row.result
            reference = topology.edge_refs
            drops = tuple(
                EdgeAmount(ref, x)
                for i, x in values.edge_drops
                if not isinstance(ref := reference[i], _Egress)
            )
            requested = -1 if values.requested == float("inf") else values.requested
            amounts[:, c, r] = (
                requested,
                values.admitted,
                values.delivered,
                values.source_drops,
                sum(drop.units for drop in drops),
            )
            termination[at] = int(values.termination)
            for name, (physical_grid, synthetic_grid) in edges.items():
                field = getattr(values, name)
                if field is None:
                    continue
                if name == "residual" and row._allowed is not None:
                    field = np.where(row._allowed, field, 0)
                physical_grid[at] = field[topology.link_edges]
                if synthetic_grid is not None:
                    for i, edge in enumerate(reference):
                        if isinstance(edge, SyntheticIngress):
                            synthetic_grid[c, r, ingress_index[edge]] = field[i]
            for name, grid in cells.items():
                field: Any
                if name in {"by_source", "by_tunnel", "plan", "cost"}:
                    field = getattr(values, "total_cost" if name == "cost" else name)
                elif name == "drops_by_edge":
                    field = drops
                elif name == "cost_distribution":
                    field = row.cost_distribution
                    if field is None:
                        field = Unavailable(
                            row.unavailable_outputs.get(name, "inapplicable")
                        )
                else:
                    raw = getattr(values, name)
                    field = None if raw is None else tuple(reference[i] for i in raw)
                if name == "by_source" and field is not None:
                    field = tuple(
                        SourceFlow(
                            _node(topology, value.source),
                            value.offered,
                            value.admitted,
                            value.delivered,
                            value.source_drops,
                            value.total_edge_drops,
                        )
                        for value in field
                    )
                elif name == "by_tunnel" and field is not None:
                    field = tuple(
                        TunnelFlow(
                            value.entry_id,
                            _node(topology, value.head),
                            _tunnel_status(value.status),
                            value.assigned,
                            value.delivered,
                            value.total_edge_drops,
                        )
                        for value in field
                    )
                elif name == "plan" and field is not None:
                    # The CLI's physical adapter has already subtracted pool hops.
                    field = _plan(topology, field, None)
                elif name == "plan":
                    field = row._mesh_plan
                grid[at] = unavailable if field is None else field
            if (
                call_amounts is not None
                and call_changes is not None
                and call_drops is not None
            ):
                call_amounts[:, c, r] = (
                    values.call_delivered,
                    -1
                    if values.call_undelivered == float("inf")
                    else values.call_undelivered,
                    values.delivery_delta,
                    values.call_source_drops,
                )
                call_changes[:, c, r] = (
                    values.routes_changed,
                    values.weights_changed,
                    values.reservations_changed,
                )
                call_drops[at] = tuple(
                    EdgeAmount(ref, x)
                    for i, x in values.call_edge_drops
                    if not isinstance(ref := reference[i], _Egress)
                )
    return CapacityAnalysis(
        q=prepared.q,
        cases=cases,
        rows=pairs,
        workers=computed.metadata.workers,
        failed=_read_only(
            np.array([c in failures for c in range(len(cases))], dtype=np.bool_)
        ),
        failures=MappingProxyType(failures),
        admission=(query.forwarding.admission,) * len(pairs),
        requested=_read_only(amounts[0]),
        admitted=_read_only(amounts[1]),
        delivered=_read_only(amounts[2]),
        source_drops=_read_only(amounts[3]),
        edge_drops=_read_only(amounts[4]),
        termination=_read_only(termination),
        ingress=ingress,
        outputs=OutputValues(
            **{
                name: EdgeValues(_read_only(a), None if b is None else _read_only(b))
                for name, (a, b) in edges.items()
            },
            **{name: _readonly_cells(grid) for name, grid in cells.items()},
            forwarding=forwardings,
            calls=None
            if call_amounts is None or call_changes is None or call_drops is None
            else CallValues(
                _read_only(call_amounts[0]),
                _read_only(call_amounts[1]),
                _read_only(call_amounts[2]),
                _read_only(call_amounts[3]),
                _readonly_cells(call_drops),
                _read_only(call_changes[0]),
                _read_only(call_changes[1]),
                _read_only(call_changes[2]),
            ),
        ),
    )
