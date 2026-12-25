"""Immutable forwarding and demand declarations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from numbers import Integral
from types import MappingProxyType
from typing import Any, Literal, TypeAlias

import netgraph_core as ngc
import numpy as np
from numpy.typing import ArrayLike

from ngraph._errors import InputError, InputPath, InputTypeError
from ngraph.model._typed_network import DirectedLink
from ngraph.model.elements import Elements
from ngraph.utils.values import (
    LIMIT,
    Number,
    as_fraction,
    choice,
    collection,
    flag,
    integer,
    optional_text,
    own,
    physical_amount,
    text,
)

_ALLOCATIONS = ("equal", "weighted", "optimized")
_TIES = (
    "fewer_hops",
    "higher_capacity",
    "higher_available_capacity",
    "higher_headroom",
)


@dataclass(frozen=True)
class RouteSpec:
    """A route given by its nodes, by its links or by the name of a support.

    A support is a named set of allowed link directions.
    """

    nodes: Sequence[int] | None = None
    links: Sequence[int] | None = None
    support: str | None = None
    head: int | None = None
    weight: int = 1

    def __post_init__(self) -> None:
        if sum(v is not None for v in (self.nodes, self.links, self.support)) != 1:
            raise InputError((), "write exactly one of nodes, links or support", self)
        head = None if self.head is None else integer(self.head, ("head",))
        if self.nodes is not None:
            nodes = tuple(
                integer(node, ("nodes", i))
                for i, node in enumerate(collection(self.nodes, ("nodes",)))
            )
            if len(nodes) < 2:
                raise InputError(
                    ("nodes",), "a node route needs at least two nodes", nodes
                )
            if head is not None:
                reason = (
                    "head disagrees with the first node"
                    if head != nodes[0]
                    else "omit head on a node route"
                )
                raise InputError(("head",), reason, head)
            own(self, nodes=nodes)
        if self.links is not None:
            links = tuple(
                integer(link, ("links", i))
                for i, link in enumerate(collection(self.links, ("links",)))
            )
            if not links:
                raise InputError(
                    ("links",), "a link route needs at least one link", links
                )
            if len(links) == 1 and head is None:
                raise InputError(
                    ("head",), "write the sending node for a one-link route", head
                )
            own(self, links=links)
        if self.support is not None and head is None:
            raise InputError(
                ("head",), "write the sending node for a support route", head
            )
        own(
            self,
            head=head,
            support=optional_text(self.support, ("support",)),
            weight=integer(self.weight, ("weight",), maximum=LIMIT),
        )


def _pinned_options(record: PinnedRoutes | PinnedDAG) -> None:
    allocation = (
        None
        if record.allocation is None
        else choice(record.allocation, ("allocation",), ("equal", "weighted"))
    )
    weights = optional_text(record.edge_weights, ("edge_weights",))
    if weights is not None and allocation != "weighted":
        raise InputError(
            ("edge_weights",),
            "write allocation='weighted' to use edge_weights",
            weights,
        )
    residual = None
    if record.residual is not None:
        if weights is not None:
            raise InputError(
                ("residual",), "write edge_weights or residual", record.residual
            )
        if allocation != "weighted":
            raise InputError(
                ("residual",),
                "write allocation='weighted' to use residual",
                record.residual,
            )
        value = np.asarray(record.residual, dtype=object)
        if value.ndim != 2 or value.shape[1] != 2:
            raise InputError(
                ("residual",), "expected [link, 2] residual units", record.residual
            )
        residual = tuple(
            tuple(
                integer(v, ("residual", i, j), maximum=LIMIT) for j, v in enumerate(row)
            )
            for i, row in enumerate(value)
        )
    own(record, allocation=allocation, edge_weights=weights, residual=residual)


@dataclass(frozen=True)
class PinnedRoutes:
    """Forwarding over named routes, each of which splits its own traffic."""

    routes: Sequence[str]
    allocation: Literal["equal", "weighted"] | None = None
    edge_weights: str | None = None
    residual: ArrayLike | None = None

    def __post_init__(self) -> None:
        routes = tuple(
            text(name, ("routes", i))
            for i, name in enumerate(collection(self.routes, ("routes",)))
        )
        if not routes:
            raise InputError(("routes",), "expected a nonempty ordered list", routes)
        own(self, routes=routes)
        _pinned_options(self)


@dataclass(frozen=True)
class PinnedDAG:
    """Forwarding over one named support, where routers split all sources together."""

    support: str
    allocation: Literal["equal", "weighted"] | None = None
    edge_weights: str | None = None
    residual: ArrayLike | None = None

    def __post_init__(self) -> None:
        own(self, support=text(self.support, ("support",)))
        _pinned_options(self)


@dataclass(frozen=True)
class ShortestPaths:
    """Forwarding over shortest paths, with an equal split by default.

    A weighted split uses the link capacities or the weight table that
    `edge_weights` names. A router that the table does not list splits
    equally, and a router that it lists needs a weight for every next hop,
    0 included.
    """

    allocation: Literal["equal", "weighted", "optimized"] = "equal"
    source_allocation: Literal["equal", "weighted", "optimized"] | None = None
    edge_weights: str | None = None
    tie_break: Literal[
        "fewer_hops", "higher_capacity", "higher_available_capacity", "higher_headroom"
    ] = "fewer_hops"
    multipath: bool = True
    parallel_edges: bool = True

    def __post_init__(self) -> None:
        own(
            self,
            allocation=choice(self.allocation, ("allocation",), _ALLOCATIONS),
            source_allocation=None
            if self.source_allocation is None
            else choice(self.source_allocation, ("source_allocation",), _ALLOCATIONS),
            edge_weights=optional_text(self.edge_weights, ("edge_weights",)),
            tie_break=choice(self.tie_break, ("tie_break",), _TIES),
            multipath=flag(self.multipath, ("multipath",)),
            parallel_edges=flag(self.parallel_edges, ("parallel_edges",)),
        )
        if self.edge_weights is not None and self.allocation != "weighted":
            raise InputError(
                ("edge_weights",),
                "write allocation='weighted' to use edge_weights",
                self.edge_weights,
            )
        self._native(None if self.edge_weights is None else [0])

    def _native(self, edge_weights) -> ngc.ShortestPaths:
        basis = None
        if self.allocation == "weighted":
            basis = (
                ngc.WeightBasis.EXPLICIT
                if edge_weights is not None
                else ngc.WeightBasis.CAPACITY
            )
        return ngc.ShortestPaths(
            allocation=ngc.RouteAllocation.__members__[self.allocation.upper()],
            source_allocation=None
            if self.source_allocation is None
            else ngc.SourceAllocation.__members__[self.source_allocation.upper()],
            weight_basis=basis,
            edge_weights=edge_weights,
            tie_break=ngc.RouteTieBreak.__members__[self.tie_break.upper()],
            multipath=self.multipath,
            parallel_edges=self.parallel_edges,
        )


def _cost_stretch(value: int | Fraction) -> Fraction:
    path = ("max_stretch",)
    if isinstance(value, (bool, np.bool_, np.timedelta64)) or not isinstance(
        value, (Integral, Fraction)
    ):
        raise InputTypeError(path, "expected an integer or Fraction", value)
    stretch = Fraction(physical_amount(value, path))
    if stretch < 1:
        raise InputError(path, "stretch must be at least one", value)
    if stretch.numerator >= 1 << 63 or stretch.denominator >= 1 << 63:
        raise InputError(path, "stretch fraction components must be below 2^63", value)
    return stretch


@dataclass(frozen=True)
class DistributedTE:
    """Tunnels that each head routes itself, within limits on cost and bandwidth.

    It applies to a mesh with an exact number of tunnels.
    """

    max_metric: int | None = None
    max_stretch: int | Fraction | None = None
    min_unreserved_bandwidth: Number = 0
    tie_break: Literal[
        "fewer_hops", "higher_capacity", "higher_available_capacity", "higher_headroom"
    ] = "fewer_hops"
    parallel_edges: bool = True

    def __post_init__(self) -> None:
        metric = (
            None
            if self.max_metric is None
            else integer(self.max_metric, ("max_metric",), maximum=1 << 63)
        )
        stretch = None
        if self.max_stretch is not None:
            if metric is not None:
                raise InputError(
                    ("max_stretch",),
                    "write max_metric or max_stretch",
                    self.max_stretch,
                )
            stretch = _cost_stretch(self.max_stretch)
        own(
            self,
            max_metric=metric,
            max_stretch=stretch,
            min_unreserved_bandwidth=physical_amount(
                self.min_unreserved_bandwidth, ("min_unreserved_bandwidth",)
            ),
            tie_break=choice(self.tie_break, ("tie_break",), _TIES),
            parallel_edges=flag(self.parallel_edges, ("parallel_edges",)),
        )


@dataclass(frozen=True)
class CentralizedTE:
    """Paths that a controller computes. Only in a mesh do they become LSPs."""

    source_allocation: Literal["equal", "weighted", "optimized"]
    source_weights: Mapping[int, int] | None = field(default=None, hash=False)
    support: str | None = None
    prefer_headroom: bool = False

    def __post_init__(self) -> None:
        allocation = choice(
            self.source_allocation, ("source_allocation",), _ALLOCATIONS
        )
        weights = self.source_weights
        if (weights is not None) != (allocation == "weighted"):
            raise InputError(
                ("source_weights",),
                "source_weights are required with weighted source allocation only",
                weights,
            )
        if weights is not None:
            if not isinstance(weights, Mapping):
                raise InputTypeError(
                    ("source_weights",),
                    "expected a mapping from source to weight",
                    weights,
                )
            weights = MappingProxyType(
                {
                    integer(key, ("source_weights",)): integer(
                        value, ("source_weights", key), maximum=LIMIT
                    )
                    for key, value in weights.items()
                }
            )
        own(
            self,
            source_allocation=allocation,
            source_weights=weights,
            support=optional_text(self.support, ("support",)),
            prefer_headroom=flag(self.prefer_headroom, ("prefer_headroom",)),
        )


def _mapping(values, path, convert):
    if not isinstance(values, Mapping):
        raise InputTypeError(path, "expected a mapping", values)
    return MappingProxyType(
        {text(key, path): convert(value, (*path, key)) for key, value in values.items()}
    )


def _directed(value, path) -> DirectedLink:
    if not isinstance(value, DirectedLink):
        raise InputTypeError(path, "expected DirectedLink", value)
    return value


def _support(values, path):
    return tuple(
        _directed(value, (*path, i)) for i, value in enumerate(collection(values, path))
    )


def _weights(values, path):
    result = []
    for i, value in enumerate(collection(values, path)):
        loc = (*path, i)
        pair = collection(value, loc)
        if len(pair) != 2:
            raise InputError(loc, "expected a (DirectedLink, weight) pair", value)
        result.append(
            (_directed(pair[0], (*loc, 0)), integer(pair[1], (*loc, 1), maximum=LIMIT))
        )
    return tuple(result)


def _route(value, path) -> RouteSpec:
    if not isinstance(value, RouteSpec):
        raise InputTypeError(path, "expected RouteSpec", value)
    return value


def _traffic_matrix(policy: ForwardingModel | Mesh) -> dict[str, Any]:
    """Check which demand the paths are computed for."""
    matrix = choice(
        policy.traffic_matrix, ("traffic_matrix",), ("forecast", "measured")
    )
    headroom = physical_amount(policy.headroom, ("headroom",), positive=True)
    if matrix == "forecast" and not isinstance(policy.routing, CentralizedTE):
        raise InputError(
            ("traffic_matrix",), "only CentralizedTE reads a traffic matrix", matrix
        )
    if headroom < 1:
        raise InputError(("headroom",), "must be at least 1", policy.headroom)
    if headroom > 1 and matrix != "forecast":
        raise InputError(
            ("headroom",), "headroom multiplies a forecast", policy.headroom
        )
    return {"traffic_matrix": matrix, "headroom": headroom}


@dataclass(frozen=True)
class ForwardingModel:
    """The routing and the admission mode of traffic that is not in a mesh.

    `routes`, `supports` and `weights` hold the definitions that `routing` names.
    """

    routing: ShortestPaths | CentralizedTE | PinnedRoutes | PinnedDAG | WCMPController
    admission: Literal["controlled", "none"] = "controlled"
    name: str | None = None
    routes: Mapping[str, RouteSpec] = field(default_factory=dict, hash=False)
    supports: Mapping[str, Sequence[DirectedLink]] = field(
        default_factory=dict, hash=False
    )
    weights: Mapping[str, Sequence[tuple[DirectedLink, int]]] = field(
        default_factory=dict, hash=False
    )
    traffic_matrix: Literal["forecast", "measured"] = "measured"
    headroom: Number = 1

    def __post_init__(self) -> None:
        routing = self.routing
        if isinstance(routing, DistributedTE):
            raise InputError(
                ("routing",), "distributed TE lays LSPs: write it in a Mesh", routing
            )
        if not isinstance(
            routing,
            (ShortestPaths, CentralizedTE, PinnedRoutes, PinnedDAG, WCMPController),
        ):
            raise InputTypeError(("routing",), "write a typed routing record", routing)
        if isinstance(routing, CentralizedTE) and routing.prefer_headroom:
            raise InputError(
                ("routing", "prefer_headroom"), "prefer_headroom requires a Mesh", True
            )
        admission = choice(self.admission, ("admission",), ("controlled", "none"))
        if isinstance(routing, WCMPController) and admission != "controlled":
            raise InputError(
                ("admission",),
                "WCMPController requires controlled admission",
                admission,
            )
        own(
            self,
            admission=admission,
            name=optional_text(self.name, ("name",)),
            routes=_mapping(self.routes, ("routes",), _route),
            supports=_mapping(self.supports, ("supports",), _support),
            weights=_mapping(self.weights, ("weights",), _weights),
            **_traffic_matrix(self),
        )


@dataclass(frozen=True)
class Mesh:
    """A named mesh with a number of tunnels from each head to each tail.

    Only centralized routing uses `supports`.
    """

    name: str
    count: int
    routing: CentralizedTE | DistributedTE
    up_to: bool = False
    admission: Literal["controlled", "none"] = "controlled"
    supports: Mapping[str, Sequence[DirectedLink]] = field(
        default_factory=dict, hash=False
    )
    traffic_matrix: Literal["forecast", "measured"] = "measured"
    headroom: Number = 1

    def __post_init__(self) -> None:
        count = integer(self.count, ("count",), minimum=1, maximum=10001)
        routing = self.routing
        if not isinstance(routing, (CentralizedTE, DistributedTE)):
            raise InputTypeError(
                ("routing",), "write CentralizedTE or DistributedTE", routing
            )
        up_to = flag(self.up_to, ("up_to",))
        if isinstance(routing, DistributedTE) and up_to:
            raise InputError(
                ("count",),
                "an up-to count is supported for CentralizedTE only; write an exact count",
                count,
            )
        supports = _mapping(self.supports, ("supports",), _support)
        if isinstance(routing, DistributedTE) and supports:
            raise InputError(
                ("supports",), "only CentralizedTE reads a support", self.supports
            )
        if (
            isinstance(routing, CentralizedTE)
            and routing.source_allocation == "weighted"
        ):
            raise InputError(
                ("routing", "source_allocation"),
                "weighted source allocation requires a ForwardingModel without LSPs",
                "weighted",
            )
        own(
            self,
            name=text(self.name, ("name",)),
            count=count,
            up_to=up_to,
            admission=choice(self.admission, ("admission",), ("controlled", "none")),
            supports=supports,
            **_traffic_matrix(self),
        )


def native_admission(admission: Literal["controlled", "none"]) -> ngc.Admission:
    """Lower the engine's admission control setting to the native API."""
    return ngc.Admission.LOSSLESS if admission == "controlled" else ngc.Admission.LOSSY


DemandPolicy: TypeAlias = ForwardingModel | Mesh


@dataclass(frozen=True)
class Flow:
    """The source and destination nodes of one flow.

    Neither end is empty. They have no node in common, unless both are the same
    single node.
    """

    sources: Sequence[int]
    destinations: Sequence[int]

    def __post_init__(self) -> None:
        sources = _flow_end(self.sources, ("sources",))
        path = ("destinations",)
        destinations = _flow_end(self.destinations, path)
        if not (len(sources) == 1 and sources == destinations) and not set(
            sources
        ).isdisjoint(destinations):
            raise InputError(
                path,
                "sources and destinations must be disjoint or one node",
                self.destinations,
            )
        own(self, sources=sources, destinations=destinations)


def _flow_end(values, path: InputPath) -> tuple[int, ...]:
    indices = tuple(
        integer(index, (*path, i)) for i, index in enumerate(collection(values, path))
    )
    if not indices or len(indices) != len(set(indices)):
        raise InputError(path, "expected nonempty distinct node indices", values)
    return indices


@dataclass(frozen=True)
class Unplaced:
    """A share accounted for under the caller's reason."""

    reason: str

    def __post_init__(self) -> None:
        own(self, reason=text(self.reason, ("reason",)))


@dataclass(frozen=True)
class Split:
    """Divide units equally over children, with extras assigned in given order."""

    children: tuple[Flow | Unplaced | Split, ...]

    def __post_init__(self) -> None:
        children = collection(self.children, ("children",))
        if not children:
            raise InputError(("children",), "expected at least one child", children)
        if not all(isinstance(child, (Flow, Unplaced, Split)) for child in children):
            raise InputTypeError(
                ("children",), "expected Flow, Unplaced or Split values", children
            )
        own(self, children=children)


@dataclass(frozen=True)
class Demand:
    """An exact physical offer divided by the caller's flow tree.

    Every leaf avoids the physical nodes, links and directions in `exclude`.
    """

    id: str
    rate: Number
    flows: Flow | Unplaced | Split
    forwarding: DemandPolicy
    priority: int = 0
    exclude: Elements = Elements()

    def __post_init__(self) -> None:
        name = text(self.id, ("id",))
        rate = physical_amount(self.rate, ("rate",))
        if not isinstance(self.flows, (Flow, Unplaced, Split)):
            raise InputTypeError(
                ("flows",), "expected Flow, Unplaced or Split", self.flows
            )
        if not isinstance(self.exclude, Elements):
            raise InputTypeError(("exclude",), "expected Elements", self.exclude)
        own(
            self,
            id=name,
            rate=rate,
            priority=integer(self.priority, ("priority",), minimum=-(1 << 63)),
        )


@dataclass(frozen=True)
class ControllerGroup:
    """A share of a router's traffic, given to one link direction or to subgroups.

    `share` counts relative to the other groups of the same parent.
    """

    share: Number = 1
    edge: DirectedLink | None = None
    children: Sequence[ControllerGroup] = ()

    def __post_init__(self) -> None:
        children = collection(self.children, ("children",))
        for i, child in enumerate(children):
            if not isinstance(child, ControllerGroup):
                raise InputTypeError(("children", i), "expected ControllerGroup", child)
        if self.edge is not None:
            _directed(self.edge, ("edge",))
        if (self.edge is None) == (not children):
            raise InputError((), "write exactly one of edge and children", self)
        own(
            self,
            share=as_fraction(physical_amount(self.share, ("share",))),
            children=children,
        )


@dataclass(frozen=True)
class ForwardingGroup:
    """The top-level groups among which one router divides its traffic."""

    router: int
    groups: Sequence[ControllerGroup]
    name: str | None = None
    """The name that refusals use. Without one they name the router."""

    def __post_init__(self) -> None:
        groups = collection(self.groups, ("groups",))
        if not groups or any(
            not isinstance(group, ControllerGroup) for group in groups
        ):
            raise InputError(
                ("groups",),
                "write one or more ControllerGroups",
                groups,
            )
        own(
            self,
            router=integer(self.router, ("router",)),
            groups=groups,
            name=optional_text(self.name, ("name",)),
        )


@dataclass(frozen=True)
class WCMPController:
    """A controller that programs weights for shortest paths (weighted ECMP).

    `scope` selects whose weights it sets: those of the source routers for each
    next hop, those of the source routers by their `forwarding_groups`, or those of
    all routers. `igp_domain` and `bgp_edge` are the routers of its domain.
    """

    scope: Literal["next_hop", "group", "all_routers"] = "next_hop"
    igp_domain: Sequence[int] = ()
    bgp_edge: Sequence[int] = ()
    forwarding_groups: Sequence[ForwardingGroup] = ()

    def __post_init__(self) -> None:
        for name in ("igp_domain", "bgp_edge"):
            own(
                self,
                **{
                    name: tuple(
                        integer(node, (name, i))
                        for i, node in enumerate(
                            collection(getattr(self, name), (name,))
                        )
                    )
                },
            )
        groups = collection(self.forwarding_groups, ("forwarding_groups",))
        seen = set()
        for i, group in enumerate(groups):
            path = ("forwarding_groups", i)
            if not isinstance(group, ForwardingGroup):
                raise InputTypeError(path, "expected ForwardingGroup", group)
            if group.router in seen:
                raise InputError(
                    (*path, "router"),
                    f"router {group.router} is named twice",
                    group.router,
                )
            seen.add(group.router)
        own(
            self,
            scope=choice(self.scope, ("scope",), ("next_hop", "group", "all_routers")),
            forwarding_groups=groups,
        )
