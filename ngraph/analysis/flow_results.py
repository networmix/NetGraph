"""Exact flow arrays and optional per-row readings."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field as _field
from fractions import Fraction
from typing import TYPE_CHECKING, Literal, TypeAlias, cast

import netgraph_core as ngc
import numpy as np
from netlab_model import ForwardingFailure
from numpy.typing import NDArray

from ngraph._errors import InputTypeError
from ngraph.model._typed_network import EdgeRef, SyntheticIngress
from ngraph.model.demand import Flow, ForwardingModel, Mesh
from ngraph.results import (
    ExpansionAccounting,
    Leaf,
    PoolHead,
)
from ngraph.utils.values import flag

if TYPE_CHECKING:
    from ngraph.analysis.cases import Case
    from ngraph.analysis.delays import _GroupReading
    from ngraph.analysis.placement import Forwarding
    from ngraph.analysis.preparation import Prepared


@dataclass(frozen=True, slots=True)
class Outputs:
    """Request additional results from `frontend.run`.

    For placement, `cost_distribution` counts delivered units by path cost
    and `delay_distribution` by one-way delay. For independent capacity
    pairs, `cost_distribution` can give marginal costs. Use `reference_cost`
    for each computed placement leaf's least healthy path cost.
    """

    edge_flows: bool = False
    loads: bool = False
    residual: bool = False
    edge_reservations: bool = False
    drops_by_edge: bool = False
    calls: bool = False
    min_cut: bool = False
    saturated_boundary_edges: bool = False
    by_source: bool = False
    by_tunnel: bool = False
    plan: bool = False
    cost: bool = False
    cost_distribution: bool = False
    forwarding: bool = False
    delay_distribution: bool = False

    reference_cost: bool = False

    def __post_init__(self):
        for name in self.__dataclass_fields__:
            object.__setattr__(self, name, flag(getattr(self, name), (name,)))


_DEFAULT_OUTPUTS = Outputs()


@dataclass(frozen=True, slots=True)
class Unavailable:
    """Why a requested reading does not have a value."""

    reason: Literal[
        "inapplicable",
        "failed",
        "mixed_cost_dag",
        "unsupported_model",
    ]


@dataclass(frozen=True, slots=True)
class EdgeValues:
    """Directed values in case, row, link and direction order."""

    links: NDArray[np.int64]
    ingress: NDArray[np.int64] | None


@dataclass(frozen=True, slots=True)
class EdgeAmount:
    """An amount at one directed edge, in units of the analysis quantum."""

    edge: EdgeRef
    units: int


@dataclass(frozen=True, slots=True)
class CallValues:
    """Readings of the action that produced each case and row."""

    delivered: NDArray[np.int64]
    undelivered: NDArray[np.int64]
    delivery_delta: NDArray[np.int64]
    source_drops: NDArray[np.int64]
    edge_drops: NDArray[np.object_]
    routes_changed: NDArray[np.bool_]
    weights_changed: NDArray[np.bool_]
    reservations_changed: NDArray[np.bool_]


NodeRef = int | PoolHead
_TunnelStatus = Literal[
    "up", "insufficient_bandwidth", "bound_exceeded", "failed", "blackholed"
]


def _tunnel_status(value) -> _TunnelStatus:
    if isinstance(value, str):
        return cast(_TunnelStatus, value)
    return cast(
        _TunnelStatus,
        "bound_exceeded"
        if value == ngc.TunnelStatus.COST_CEILING_EXCEEDED
        else value.name.lower(),
    )


@dataclass(frozen=True, slots=True)
class SourceFlow:
    """Admission, delivery and losses at one source."""

    source: NodeRef
    offered: int | None
    admitted: int
    delivered: int
    source_drops: int
    edge_drops: int


@dataclass(frozen=True, slots=True)
class DeadCap:
    """The share reserved for a top-level group with no live member at a router."""

    destination: int
    router: int
    group: int
    cap: Fraction


@dataclass(frozen=True, slots=True)
class Tunnel:
    """One installed path entry, with no hops if setup failed."""

    entry_id: int
    head: NodeRef
    destination: int | None
    local_index: int
    hops: tuple[EdgeRef, ...] | None
    path_cost: int | None
    weight: int
    status: _TunnelStatus
    requested_bandwidth: int
    reserved_bandwidth: int
    planned_bandwidth: int


@dataclass(frozen=True, slots=True)
class TunnelFlow:
    """Carried amounts and losses of one installed path entry."""

    entry_id: int
    head: NodeRef
    status: _TunnelStatus
    assigned: int
    delivered: int
    total_edge_drops: int


@dataclass(frozen=True, slots=True)
class TunnelPlan:
    """Setup of one row's tunnels, with costs over physical links only."""

    tunnels_per_head: int
    design_demand: int | None
    design_by_head: tuple[tuple[NodeRef, int], ...]
    total_reserved_bandwidth: int
    heads_with_capacity: tuple[NodeRef, ...] | None
    insufficient_resolution: bool | None
    max_fractional_bandwidth_per_tunnel: Fraction | None
    max_bandwidth_per_tunnel: int | None
    planned_bandwidth_per_tunnel: int | None
    total_planned_bandwidth: int | None
    total_tunnel_cost: int | None
    headroom_penalty: int | None
    max_lossless_offer: int | None


@dataclass(frozen=True, slots=True, init=False)
class Program:
    """Public description of the program installed for one row."""

    sources: tuple[NodeRef, ...]
    destinations: tuple[int, ...]
    source_weights: tuple[tuple[NodeRef, int], ...] | None
    tunnels: tuple[Tunnel, ...]

    def __init__(self) -> None:
        raise InputTypeError((), "read programs from Forwarding.programs", None)

    @classmethod
    def _create(cls, sources, destinations, source_weights, tunnels):
        value = object.__new__(cls)
        for key, field in zip(
            ("sources", "destinations", "source_weights", "tunnels"),
            (sources, destinations, source_weights, tunnels),
            strict=True,
        ):
            object.__setattr__(value, key, field)
        return value


Cells: TypeAlias = NDArray[np.object_]
"""Read-only case-by-row cells, each containing the requested value or Unavailable."""


@dataclass(frozen=True, slots=True)
class OutputValues:
    """Native readings retained for the calculation. Absent readings are `None`.

    The solver can retain extra fields for accounting, bounds or publication.
    """

    edge_flows: EdgeValues | None = None
    loads: NDArray[np.int64] | None = None
    scope_loads: NDArray[np.int64] | None = None
    residual: EdgeValues | None = None
    edge_reservations: EdgeValues | None = None
    drops_by_edge: Cells | None = None
    calls: CallValues | None = None
    min_cut: Cells | None = None
    saturated_boundary_edges: Cells | None = None
    by_source: Cells | None = None
    by_tunnel: Cells | None = None
    plan: Cells | None = None
    cost: Cells | None = None
    cost_distribution: Cells | None = None
    forwarding: tuple[Forwarding | Unavailable, ...] | None = None
    delay_distribution: Cells | None = None


@dataclass(frozen=True, slots=True, eq=False)
class FlowAnalysis:
    """Read flow arrays by case, then by row.

    Multiply the integer counts in `delivered` by `q` to get rates.
    Check `failed` and `failures` before using a case's counts.
    """

    q: Fraction
    cases: tuple[Case, ...]
    workers: int
    failed: NDArray[np.bool_]
    failures: Mapping[int, ForwardingFailure]
    admission: tuple[Literal["controlled", "none"], ...]
    """Admission mode of each row. Installed replay uses none."""
    requested: NDArray[np.int64]
    admitted: NDArray[np.int64]
    delivered: NDArray[np.int64]
    source_drops: NDArray[np.int64]
    edge_drops: NDArray[np.int64]
    termination: NDArray[np.int8]
    ingress: tuple[SyntheticIngress, ...]
    outputs: OutputValues


@dataclass(frozen=True, slots=True, eq=False)
class PlacementAnalysis(FlowAnalysis):
    """Placement with independently indexed rows, priorities and load scopes.

    Each priority uses the service and reservable bandwidth left by earlier
    installations.
    """

    rows: tuple[Leaf, ...]
    scale: Fraction
    reference: NDArray[np.int64]
    accounting: tuple[ExpansionAccounting, ...]
    dead_caps: NDArray[np.object_]
    priorities: tuple[int, ...]
    scopes: tuple[ForwardingModel | Mesh, ...]
    scope_of: NDArray[np.int64]
    _prepared: Prepared
    _path_refused: NDArray[np.int64]
    _offered: NDArray[np.int64]
    """What every row offered in every case, before admission."""
    _case_residual: NDArray[np.int64] | None = None
    _delay_within: tuple[tuple[_GroupReading, ...] | None, ...] | None = _field(
        default=None, repr=False
    )

    reference_cost: tuple[int | None, ...] | None = None
    """Least healthy physical path cost per placement row, or None for an unreachable row."""


@dataclass(frozen=True, slots=True, eq=False)
class CapacityAnalysis(FlowAnalysis):
    """Independent capacity answers indexed by case and endpoint pair."""

    rows: tuple[Flow, ...]
