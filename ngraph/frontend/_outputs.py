"""Assemble typed study readings on the model case, state and row axes."""

from __future__ import annotations

from dataclasses import replace as _replace
from functools import cached_property as _cached_property
from typing import Any as _Any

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
from numpy.typing import NDArray as _NDArray

from ngraph.analysis.cases import Elements as _Elements
from ngraph.analysis.flow_results import _tunnel_status
from ngraph.analysis.preparation import Prepared as _Prepared
from ngraph.analysis.topology import _Egress
from ngraph.analysis.topology import _Topology as _Compiled
from ngraph.model._typed_network import DirectedLink as _DirectedLink
from ngraph.model._typed_network import SyntheticIngress as _SyntheticIngress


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


_Units = _NDArray[_np.int64]
_Ingress = dict[_OutputPosition | None, tuple[tuple[_PoolIngress, int], ...]]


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

    def on(self, topology: _Compiled) -> _Edges:
        """Map the indices of a graph that a case has for itself."""
        if topology is self._topology:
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


def _capacity_readings(edges: _Edges, cases, flags, pair_count, failures):
    """Map native capacity results to readings by case and endpoint pair."""
    from netlab_model import (
        CaseOutputs,
        DenseOutput,
        OutputRow,
        TunnelFlow,
        TunnelSource,
    )

    positions = tuple((i, 0) for i in range(pair_count))
    ordered_links = tuple(map(int, edges.link_rows))
    solved = tuple(i for i in range(len(cases)) if i not in failures)
    inapplicable = _OutputUnavailable("inapplicable")
    dense = {}
    for name in ("residual", "edge_reservations"):
        if not getattr(flags, name):
            continue
        data = _np.zeros(
            (len(solved), pair_count, 2, len(ordered_links)), dtype=_np.int64
        )
        unavailable = {}
        for at, case in enumerate(solved):
            for i, row in enumerate(cases[case]):
                if row is None:
                    unavailable.setdefault(case, {})[i, 0] = inapplicable
                    continue
                values = getattr(row.result, name)
                if name == "residual" and row.closed is not None:
                    # Core gives a new array on each read.
                    values[row.closed] = 0
                data[at, i] = edges.on(row.topology).directions(values)
        dense[name] = DenseOutput(
            data, solved, ordered_links, positions, unavailable=unavailable, ingress={}
        )

    def convert(name, row):
        if row is None:
            return inapplicable
        result = row.result
        own = edges.on(row.topology)
        topology = row.topology

        def head(node):
            return _TunnelHead(own.nodes[topology.node_names[node]])

        if name == "cost_distribution":
            return row.cost_distribution or _OutputUnavailable("unsupported_model")
        if name == "saturated_boundary_edges":
            return tuple(map(own.read, row.saturated_boundary))
        if name == "min_cut":
            if result.min_cut is None:
                return inapplicable
            return _MinCut(
                tuple(
                    own.read(edge)
                    for edge in result.min_cut
                    if isinstance(topology.edge_refs[edge], _DirectedLink)
                )
            )
        if name == "drops_by_edge":
            return tuple((own.read(edge), units) for edge, units in result.edge_drops)
        if name == "by_source":
            return tuple(
                TunnelSource(
                    head(item.source),
                    item.offered,
                    item.admitted,
                    item.delivered,
                    item.source_drops,
                    item.total_edge_drops,
                )
                for item in result.by_source
            )
        if name == "by_tunnel":
            return tuple(
                TunnelFlow(
                    item.entry_id,
                    head(item.head),
                    _tunnel_status(item.status),
                    item.assigned,
                    item.delivered,
                    item.total_edge_drops,
                )
                for item in result.by_tunnel
            )
        # No tunnel count is declared, so there is no plan to size tunnels by.
        return inapplicable

    ragged: dict[str, _Any] = {
        name: {
            case: tuple(
                OutputRow(i, 0, convert(name, row)) for i, row in enumerate(cases[case])
            )
            for case in solved
        }
        for name in (
            "min_cut",
            "saturated_boundary_edges",
            "drops_by_edge",
            "cost_distribution",
            "plan",
            "by_source",
            "by_tunnel",
        )
        if getattr(flags, name)
    }
    return CaseOutputs(len(cases), failures=failures, **dense, **ragged)
