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
from ngraph.model.demand import ForwardingModel, Mesh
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
    """Extra readings to request from `frontend.run`.

    A row is a leaf of a placement or a pair of a `max_flow` question. A
    question refuses some of the readings that it cannot give and marks others
    as `Unavailable`.

    - `edge_flows`: the traffic of each row on every link direction.
    - `loads`: the traffic on every link direction, by domain or mesh.
    - `residual`: the capacity that is left on every link direction.
    - `edge_reservations`: the bandwidth that tunnels reserve on every direction.
    - `drops_by_edge`: the units that each row loses on every direction.
    - `calls`: delivery, loss and forwarding changes from the last engine call,
      as `CallValues`.
    - `min_cut`: a minimum cut, for a flow that may be split freely.
    - `saturated_boundary_edges`: the full directions that lead out of the part
      of the network that a row's sources can still reach.
    - `by_source`: admission, delivery and losses by source, as `SourceFlow`.
    - `by_tunnel`: delivery and losses by tunnel, as `TunnelFlow`.
    - `plan`: how tunnels were set up, as `TunnelPlan`.
    - `cost`: the total path cost of the traffic.
    - `cost_distribution`: delivered units by path cost, or for a `max_flow`
      pair the marginal cost of a growing flow.
    - `delay_distribution`: delivered units by one-way delay.
    - `forwarding`: the installed forwarding, as `Forwarding`. Python only.
    - `reference_cost`: the cost of the cheapest path of each placement leaf in
      the healthy network. Python only.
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
    """Stands in place of a requested reading that has no value, with the reason."""

    reason: Literal[
        "inapplicable",
        "failed",
        "mixed_cost_dag",
        "unsupported_model",
    ]


@dataclass(frozen=True, slots=True)
class EdgeValues:
    """Values for link directions, indexed by case, row, link and direction.

    `ingress` has the values of the attachments of source pools, indexed by case,
    row and position in the `ingress` of the analysis.
    """

    links: NDArray[np.int64]
    ingress: NDArray[np.int64] | None


@dataclass(frozen=True, slots=True)
class EdgeAmount:
    """An amount on one link direction, in units of the quantum `q`."""

    edge: EdgeRef
    units: int


@dataclass(frozen=True, slots=True)
class CallValues:
    """Delivery, loss and forwarding changes from the last engine call, by case and row.

    Traffic amounts count units of `q`. `delivery_delta` is the change in
    delivery attributable to the call.
    """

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
    """The share of a top-level forwarding group whose members have all failed.

    The router keeps this share, `cap`, for the group and the traffic is lost.
    """

    destination: int
    router: int
    group: int
    cap: Fraction


@dataclass(frozen=True, slots=True)
class Tunnel:
    """One tunnel of an installed forwarding. `hops` is `None` if setup failed."""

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
    """What one tunnel was assigned, delivered and lost."""

    entry_id: int
    head: NodeRef
    status: _TunnelStatus
    assigned: int
    delivered: int
    total_edge_drops: int


@dataclass(frozen=True, slots=True)
class PairPlan:
    """The tunnels of a mesh between one head and tail, for all the demands on them.

    `bandwidth` is what they are planned with together, or reserve in a `distributed_te`
    mesh. It is less than `design_demand` if some share fits on no path.
    """

    head: NodeRef
    destination: int
    design_demand: int
    tunnel_count: int
    tunnels_up: int
    bandwidth: int


@dataclass(frozen=True, slots=True)
class TunnelPlan:
    """How the tunnels that one row uses were set up, for all the demands on them.

    Only `total_reserved_bandwidth` is the part of the row alone. Costs count physical links.
    """

    design_demand: int
    pairs: tuple[PairPlan, ...]
    total_reserved_bandwidth: int
    total_planned_bandwidth: int | None
    total_tunnel_cost: int | None
    headroom_penalty: int | None
    max_lossless_offer: int | None


@dataclass(frozen=True, slots=True, init=False)
class Program:
    """The forwarding that was installed for one row."""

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
"""A read-only array by case and row. Each cell holds the reading or `Unavailable`."""


@dataclass(frozen=True, slots=True)
class OutputValues:
    """The readings of an analysis, with `None` for those that it does not have.

    It can have more than was requested, because the calculation itself needs some.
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
    """Results as arrays that are indexed by case and then by row.

    Amounts count units of `q`, so `delivered` times `q` is a rate. The counts of a
    case that `failed` marks are not valid, and `failures` gives the reason.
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
    """The result of a placement. Its rows are the leaves of the demands.

    Priorities are placed in order, and each one uses the capacity and the
    reservable bandwidth that the earlier ones left. `scopes` are the domains and
    meshes for which loads are summed, and `scope_of` gives the scope of each row.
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
