"""Assemble typed study readings on the model case, state and row axes."""

from __future__ import annotations

from collections.abc import Callable as _Callable
from collections.abc import Mapping as _Mapping
from collections.abc import Sequence as _Sequence
from copy import copy as _copy
from dataclasses import replace as _replace
from functools import cached_property as _cached_property
from io import BytesIO as _BytesIO
from math import prod as _prod
from typing import Any as _Any
from typing import TypeVar as _TypeVar
from typing import cast as _cast

import netgraph_core as _ngc
import netlab_model as _nm
import numpy as _np
from netlab_model import DirectedEdge as _ModelEdge
from netlab_model import ForwardingModel as _ForwardingInput
from netlab_model import MinCut as _MinCut
from netlab_model import OutputPosition as _OutputPosition
from netlab_model import OutputUnavailable as _OutputUnavailable
from netlab_model import PoolIngress as _PoolIngress
from netlab_model import Request as _Request
from netlab_model import ResultEdge as _ResultEdge
from netlab_model import TunnelHead as _TunnelHead
from netlab_model import TunnelPlan as _TunnelPlan
from numpy.typing import NDArray as _NDArray

from ngraph.analysis.cases import Case as _Case
from ngraph.analysis.cases import Elements as _Elements
from ngraph.analysis.flow_results import _tunnel_status
from ngraph.analysis.outputs import _PhysicalResult
from ngraph.analysis.preparation import Prepared as _Prepared
from ngraph.analysis.topology import _Egress, _intersect_exclusions
from ngraph.model._typed_network import DirectedLink as _DirectedLink
from ngraph.model._typed_network import SyntheticIngress as _SyntheticIngress
from ngraph.results import PoolMetadata as _PoolMetadata
from ngraph.results import _CapacityRow, _SelfPair


def _native_node_rows(request: _Request) -> dict[str, int]:
    addresses = request.model.nodes.addresses
    return {addresses[row]: row for row in map(int, request.network.leaves)}


def _elements(
    targets: _nm.ActionTargets, nodes: dict[int, int], wires: dict[int, int]
) -> _Elements:
    """Map resolved exclusions to public engine indices."""
    return _Elements(
        nodes=tuple(sorted(nodes[row] for row in targets.nodes)),
        links=tuple(sorted(wires[row] for row in targets.links)),
        edges=tuple(
            _DirectedLink(wires[wire], nodes[sender]) for wire, sender in targets.edges
        ),
    )


def _authored_group_names(
    request: _Request, declaration: _ForwardingInput | None = None
) -> dict[str, str]:
    """Translate router identities in the owning forwarding declaration."""
    names: dict[str, str] = {}
    addresses = request.model.nodes.addresses
    declarations = (
        (declaration,)
        if declaration is not None
        else (
            request.forwarding_models[index]
            for index in dict.fromkeys(request.demands.forwarding)
        )
    )
    for model in declarations:
        for name, group in model.forwarding_groups.items():
            names.setdefault(addresses[group.router], name)
    return names


def _pool_head(pool: _PoolMetadata, nodes: _Mapping[str, int]) -> _TunnelHead:
    return _TunnelHead(
        None, tuple(sorted(nodes[name] for name in pool.physical_sources))
    )


def _tunnel_head(
    bound: _Prepared, pool: _PoolMetadata | None, nodes: _Mapping[str, int]
) -> _Callable[[int], _TunnelHead]:
    def head(index: int) -> _TunnelHead:
        if (
            pool is not None
            and bound._topology.pool_heads[pool.head.owner, pool._tail] == index
        ):
            return _pool_head(pool, nodes)
        return _TunnelHead(nodes[bound._topology.node_names[index]])

    return head


def _tunnel_plan(
    bound: _Prepared,
    plan: _ngc.TunnelPlan,
    pool: _PoolMetadata | None,
    nodes: _Mapping[str, int],
) -> _TunnelPlan:
    head = _tunnel_head(bound, pool, nodes)
    live = plan.heads_with_capacity
    return _TunnelPlan(
        plan.tunnels_per_head,
        plan.design_demand,
        tuple((head(index), units) for index, units in plan.design_by_head),
        plan.total_reserved_bandwidth,
        None if live is None else tuple(map(head, live)),
        plan.insufficient_resolution,
        plan.max_fractional_bandwidth_per_tunnel,
        plan.max_bandwidth_per_tunnel,
        plan.planned_bandwidth_per_tunnel,
        plan.total_planned_bandwidth,
        plan.total_tunnel_cost,
        plan.headroom_penalty,
        plan.max_lossless_offer,
    )


_Units = _NDArray[_np.int64]
_PositionValues = dict[_OutputPosition, _OutputUnavailable]
_Ingress = dict[_OutputPosition | None, tuple[tuple[_PoolIngress, int], ...]]
_Positions = tuple[_OutputPosition, ...]


class _ArrayBuffer:
    """Fill an integer array in place and publish its storage as immutable bytes."""

    def __init__(self, shape: tuple[int, ...]) -> None:
        self._storage = _BytesIO(bytes(_prod(shape) * _np.dtype(_np.int64).itemsize))
        self.values = _np.frombuffer(
            self._storage.getbuffer(), dtype=_np.int64
        ).reshape(shape)

    def read_only(self) -> _Units:
        shape = self.values.shape
        del self.values
        # With no writable view left, CPython's BytesIO hands over its buffer.
        data = self._storage.getvalue()
        self._storage.close()  # Raises BufferError if a writable view is still held.
        self.values = _np.frombuffer(data, dtype=_np.int64).reshape(shape)
        return self.values


_DownEdges = _NDArray[_np.bool_]
_Row = _TypeVar("_Row", bound=_CapacityRow | _SelfPair)


class _MaskedResidual:
    """A native result's fields with its residual projected onto live edges."""

    __slots__ = ("_native", "_down")

    def __init__(self, native: _ngc.PlacementResult, down: _DownEdges) -> None:
        self._native = native
        self._down = down

    @property
    def residual(self) -> _Units | None:
        # The native binding returns a fresh snapshot on each read.
        residual = self._native.residual
        if residual is not None:
            residual[self._down] = 0
        return residual

    def __getattr__(self, name: str) -> _Any:
        if name in _MaskedResidual.__slots__:
            raise AttributeError(name)
        return getattr(self._native, name)

    def __repr__(self) -> str:
        return repr(self._native)

    def __copy__(self) -> _MaskedResidual:
        return _MaskedResidual(_copy(self._native), self._down)

    def __dir__(self) -> list[str]:
        return sorted(set(super().__dir__()) | set(dir(self._native)))


def _mask_residual_rows(
    edges: _Edges, rows: tuple[_Row, ...], case: _Case
) -> tuple[_Row, ...]:
    # A case's graph can number the directions in its own order.
    return tuple(
        row
        if isinstance(row, _SelfPair)
        or (down := edges.for_capacity_row(row).down(case)) is None
        else _replace(
            row,
            result=_cast(
                _ngc.PlacementResult,
                row.result._masked(down)
                if isinstance(row.result, _PhysicalResult)
                else _MaskedResidual(row.result, down),
            ),
        )
        for row in rows
    )


class _Edges:
    """Map prepared edge indices to the model's link and pool identities."""

    def __init__(
        self,
        bound: _Prepared,
        request: _Request,
    ) -> None:
        self.bound = bound
        self.request = request
        self.model = request.model
        self._topology = bound._topology
        self.link_rows = request.network.link_rows

    def for_capacity_row(self, row) -> _Edges:
        topology = row._topology if isinstance(row, _CapacityRow) else None
        if topology is None or topology is self._topology:
            return self
        return _Edges(_replace(self.bound, _topology=topology), self.request)

    @_cached_property
    def nodes(self) -> dict[str, int]:
        return _native_node_rows(self.request)

    @_cached_property
    def group_names(self) -> dict[str, str]:
        return _authored_group_names(self.request)

    @_cached_property
    def case_rows(self) -> tuple[dict[int, int], dict[int, int]]:
        return (
            {
                row: self._topology._public_id_by_name[name]
                for name, row in self.nodes.items()
            },
            {row: i for i, row in enumerate(self.link_rows.tolist())},
        )

    @_cached_property
    def _model_link_rows(self) -> list[int]:
        return self.link_rows.tolist()

    @_cached_property
    def _load_edges(self) -> _NDArray[_np.int64]:
        return self._topology.link_edges.T

    @_cached_property
    def pools(self) -> dict[int, tuple[tuple[int, int | None], _PoolIngress]]:
        if not self._topology.pool_heads:
            return {}
        sources = {
            i: self.nodes[name] for i, name in enumerate(self._topology._public_names)
        }
        rosters: dict[tuple[int, int | None], list[int]] = {}
        attachments = []
        for i, edge in enumerate(self._topology.edge_refs):
            if isinstance(edge, _SyntheticIngress):
                key = edge.owner, edge.tail
                rosters.setdefault(key, []).append(sources[edge.source])
                attachments.append((i, key, edge.source))
        groups = {pool: tuple(sorted(rows)) for pool, rows in rosters.items()}
        tails = {
            entry.key: sources[entry.pair[2]]
            for entry in self._topology._ingresses
            if entry.pair is not None
        }
        return {
            i: (key, _PoolIngress(groups[key], sources[source], tails[key]))
            for i, key, source in attachments
        }

    def down(self, exclusions: _Case) -> _DownEdges | None:
        if exclusions.nodes or exclusions.links or exclusions.edges:
            topology = self._topology
            nodes = _cast(tuple[int, ...], exclusions.nodes)
            links = topology.link_edges[
                list(_cast(tuple[int, ...], exclusions.links))
            ].ravel()
            mask = _intersect_exclusions(
                topology,
                nodes,
                (
                    *map(int, links),
                    *(
                        topology._directed_edge(e)
                        for e in exclusions.edges
                        if isinstance(e, _DirectedLink)
                    ),
                ),
            )
        else:
            mask = self._topology.disabled
        down = ~mask.edge_allowed()
        return down if down.any() else None

    def directions(self, values: _Any) -> _Units:
        if values is None:
            return _np.zeros(self._load_edges.shape, dtype=_np.int64)
        return _np.asarray(values, dtype=_np.int64)[self._load_edges]

    def read(self, index: int) -> _ResultEdge:
        edge = self._topology.edge_refs[index]
        assert not isinstance(edge, _Egress), "terminal plumbing is not a result edge"
        return self.edge(edge)

    def edge(self, edge: _DirectedLink | _SyntheticIngress) -> _ResultEdge:
        if isinstance(edge, _DirectedLink):
            return _ModelEdge(
                self._model_link_rows[edge.link],
                self.nodes[self._topology._public_names[edge.from_]],
            )
        return self.pools[self._topology._edge_id_by_ref[edge]][1]

    def amounts(
        self, values: _Any, pool: _PoolMetadata | None = None
    ) -> tuple[tuple[_PoolIngress, int], ...]:
        if values is None:
            return ()
        return tuple(
            (edge, int(values[i]))
            for i, (name, edge) in self.pools.items()
            if pool is None or (pool.head.owner, pool._tail) == name
        )

    def boundary(
        self, indices: _Sequence[int] | None
    ) -> tuple[_ResultEdge, ...] | _OutputUnavailable:
        if indices is None:
            return _OutputUnavailable("inapplicable")
        return tuple(map(self.read, indices))

    def cut(self, indices: _Sequence[int] | None) -> _MinCut | _OutputUnavailable:
        edges = self.boundary(indices)
        return _MinCut(edges) if isinstance(edges, tuple) else edges


def _capacity_readings(edges: _Edges, cases, flags, pair_count, failures):
    """Map native capacity results to readings by case and endpoint pair."""
    from netlab_model import (
        CaseOutputs,
        DenseOutput,
        OutputRow,
        TunnelFlow,
        TunnelSource,
    )

    count = len(cases)
    positions = tuple((i, 0) for i in range(pair_count))
    ordered_links = tuple(map(int, edges.link_rows))
    case_positions = tuple(i for i in range(count) if i not in failures)
    dense = {}
    ragged = {}

    for name in ("residual", "edge_reservations"):
        if not getattr(flags, name):
            continue
        data = _np.zeros(
            (len(case_positions), len(positions), 2, len(ordered_links)),
            dtype=_np.int64,
        )
        unavailable = {}
        ingress = {}
        for at, case in enumerate(case_positions):
            rows = cases[case]
            missing = {}
            attachments = {}
            for i, row in enumerate(rows):
                if isinstance(row, _SelfPair):
                    missing[i, 0] = _OutputUnavailable("inapplicable")
                    continue
                bound = edges.for_capacity_row(row)
                values = getattr(row.result, name)
                data[at, i] = bound.directions(values)
                if name != "residual" and row.pool is not None:
                    attachments[i, 0] = bound.amounts(values, row.pool)
            if missing:
                unavailable[case] = missing
            if attachments:
                ingress[case] = attachments
        dense[name] = DenseOutput(
            data,
            case_positions,
            ordered_links,
            positions,
            unavailable=unavailable,
            ingress=ingress,
        )

    def convert(name, row):
        if isinstance(row, _SelfPair):
            return _OutputUnavailable("inapplicable")
        bound = edges.for_capacity_row(row)
        value = row.result
        head = _tunnel_head(bound.bound, row.pool, bound.nodes)
        if name == "min_cut":
            return bound.cut(value.min_cut)
        if name == "saturated_boundary_edges":
            return bound.boundary(value.saturated_boundary_edges)
        if name == "drops_by_edge":
            return tuple((bound.read(edge), units) for edge, units in value.edge_drops)
        if name == "cost_distribution":
            return (
                row.cost_distribution
                if row.cost_distribution is not None
                else _OutputUnavailable(
                    row.unavailable_outputs.get("cost_distribution", "inapplicable")
                )
            )
        if name == "plan":
            return (
                _OutputUnavailable("inapplicable")
                if value.plan is None
                else _tunnel_plan(bound.bound, value.plan, row.pool, bound.nodes)
            )
        if name == "by_source":
            return (
                _OutputUnavailable("inapplicable")
                if value.by_source is None
                else tuple(
                    TunnelSource(
                        head(item.source),
                        item.offered,
                        item.admitted,
                        item.delivered,
                        item.source_drops,
                        item.total_edge_drops,
                    )
                    for item in value.by_source
                )
            )
        return tuple(
            TunnelFlow(
                item.entry_id,
                head(item.head),
                _tunnel_status(item.status),
                item.assigned,
                item.delivered,
                item.total_edge_drops,
            )
            for item in value.by_tunnel
        )

    for name in (
        "min_cut",
        "saturated_boundary_edges",
        "drops_by_edge",
        "cost_distribution",
        "plan",
        "by_source",
        "by_tunnel",
    ):
        if getattr(flags, name):
            ragged[name] = {
                case: tuple(
                    OutputRow(i, 0, convert(name, row)) for i, row in enumerate(rows)
                )
                for case in case_positions
                for rows in (cases[case],)
            }
    return CaseOutputs(
        count,
        residual=dense.get("residual"),
        edge_reservations=dense.get("edge_reservations"),
        failures=failures,
        **ragged,
    )
