"""Compile indexed physical links and finite TE ingresses into one native graph."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from functools import cached_property
from types import MappingProxyType
from typing import TYPE_CHECKING

import netgraph_core as ngc
import numpy as np
from numpy.typing import NDArray

from ngraph._errors import InputError, InputTypeError, _CapacitySumRangeError
from ngraph.analysis.units import (
    LIMIT,
    _capacity_array,
    _capacity_outside_domain,
    _capacity_units,
    _fits_float,
)
from ngraph.model import _typed_network as indexed
from ngraph.model._typed_network import Network
from ngraph.utils.values import address_order

__all__: tuple[str, ...] = ()


if TYPE_CHECKING:
    from ngraph.analysis.weights import WeightTable
    from ngraph.model.demand import RouteSpec
    from ngraph.results import Roster, UnitsReport


@dataclass(frozen=True)
class Prepared:
    """One graph, quantum and mapping of roster names to bound rosters."""

    network: Network
    _topology: _Topology = field(repr=False, compare=False)
    rosters: Mapping[str, Roster]
    units_report: UnitsReport
    _columns: _ColumnInput = field(repr=False, compare=False)
    _physical: _Topology = field(repr=False, compare=False)
    _graphs: Mapping[tuple[_Ingress, ...], _Topology] = field(repr=False, compare=False)

    @property
    def q(self) -> Fraction:
        """The exact bandwidth unit, used for the prepared graph and every evaluated case."""
        return self.units_report.q

    def _graph_for(self, ingresses, path, value=None):
        if not ingresses:
            return self._physical
        graph = self._graphs.get(tuple(ingresses))
        if graph is not None:
            return graph
        return _compile_columns(
            self._columns, self._physical.q, ingresses, path=path, value=value
        )


def _check_prepared(prepared: object) -> None:
    if not isinstance(prepared, Prepared):
        raise InputTypeError(("prepared",), "expected Prepared", prepared)


_PoolKey = tuple[int, int | None]


@dataclass(frozen=True)
class _Egress:
    """Private attachment from a physical tail to its delivery endpoint."""

    tail: int


@dataclass(frozen=True)
class _Topology:
    """One engine graph with its network labels; per-edge arrays follow ``edge_refs``.

    ``link_edges[j]`` gives the native edge IDs sent from ``link_source[j]`` and
    from ``link_target[j]``, in that order. References are in native edge order.
    node_names is indexed by typed native rank. The two inverse maps
    translate native ranks and the caller's node columns independently of
    link rows. pool_heads maps each (row owner, tail) to its synthetic head.
    """

    graph: ngc.Graph
    node_names: tuple[str, ...]
    node_id_by_name: Mapping[str, int]
    edge_refs: tuple[indexed.EdgeRef | _Egress, ...]
    link_edges: NDArray[np.int64]
    disabled: ngc.Eligibility
    q: float
    pool_heads: Mapping[_PoolKey, int]
    _ingresses: tuple[_Ingress, ...]
    _link_capacity: NDArray = field(repr=False, compare=False)
    _link_metric: NDArray[np.int64] = field(repr=False, compare=False)
    _link_source: NDArray[np.int64] = field(repr=False, compare=False)
    _link_target: NDArray[np.int64] = field(repr=False, compare=False)
    _link_labels: tuple[str, ...] | None = field(
        default=None, repr=False, compare=False
    )
    _routing_domains: tuple[indexed.RoutingDomain, ...] = ()
    _routing_domain_labels: tuple[str, ...] = ()
    _native_nodes: tuple[int, ...] = ()
    _public_nodes: tuple[int, ...] = ()

    def native_nodes(self, nodes: Sequence[int]) -> tuple[int, ...]:
        """Translate caller indices without changing their order."""
        return tuple(self._native_nodes[index] for index in nodes)

    @cached_property
    def _public_names(self) -> tuple[str, ...]:
        return tuple(self.node_names[rank] for rank in self._native_nodes)

    @cached_property
    def _public_id_by_name(self) -> dict[str, int]:
        return dict(
            zip(self._public_names, range(len(self._public_names)), strict=True)
        )

    @cached_property
    def _base_directional_units(self) -> NDArray[np.int64]:
        """Immutable compiled capacities in the caller's link and direction order."""
        return indexed._read_only(self.graph.edge_capacity_units()[self.link_edges])

    @cached_property
    def _cost_sum(self) -> int:
        return sum(self.graph.edge_costs().tolist())

    @cached_property
    def _graph_amounts(self):
        """One physical graph's exact units, costs and directional headroom."""
        physical = self.link_edges.ravel()
        caps = self.graph.edge_capacity_units()[physical].tolist()
        costs = self.graph.edge_costs()[physical].tolist()
        outgoing = [0] * len(self.node_names)
        for node, cap in zip(
            self.graph.edge_sources()[physical].tolist(), caps, strict=True
        ):
            outgoing[self._public_nodes[node]] += cap
        return sum(caps), sum(costs), outgoing

    @cached_property
    def _domain_memberships(self) -> dict[int, set[int]]:
        memberships: dict[int, set[int]] = {}
        for i, domain in enumerate(self._routing_domains):
            for node in domain.nodes:
                memberships.setdefault(node, set()).add(i)
        return memberships

    @cached_property
    def _transit_groups(self) -> dict[frozenset[int], list[int]]:
        # Routers with the same memberships always open or close together.
        groups: dict[frozenset[int], list[int]] = {}
        for node, owners in self._domain_memberships.items():
            if not any(self._routing_domains[i].transit for i in owners):
                groups.setdefault(frozenset(owners), []).append(node)
        return groups

    def _barred_nodes(
        self, sources: Sequence[int], destinations: Sequence[int]
    ) -> tuple[int, ...]:
        groups = self._transit_groups
        if not groups:
            return ()
        endpoint_domains: set[int] = set()
        for end in (*sources, *destinations):
            if end in self._domain_memberships:
                endpoint_domains.update(self._domain_memberships[end])
        return tuple(
            node
            for owners, nodes in groups.items()
            if owners.isdisjoint(endpoint_domains)
            for node in nodes
        )

    def _routing_mask(
        self, mask: ngc.Eligibility, nodes: Sequence[int], edges: Sequence[int] = ()
    ) -> ngc.Eligibility:
        if not nodes and not edges:
            return mask
        return ngc.Eligibility.intersect(
            mask, self.graph.eligibility(excluded_nodes=nodes, excluded_edges=edges)
        )

    def _domain_labels(self, node: int) -> str:
        labels = self._routing_domain_labels
        return ", ".join(
            repr(labels[i]) if labels else f"routing_domains[{i}]"
            for i in sorted(self._domain_memberships[node])
        )

    @cached_property
    def _input_order(self) -> NDArray[np.intp]:
        return np.argsort(self.graph.input_positions())

    def _link_label(self, index: int) -> str:
        return str(index) if self._link_labels is None else self._link_labels[index]

    def _link_side(self, ref: indexed.DirectedLink) -> int:
        if ref.link >= len(self.link_edges):
            raise InputError(("link",), "unknown link", ref.link)
        return indexed._sending_side(
            int(self._link_source[ref.link]), int(self._link_target[ref.link]), ref
        )

    def _directed_edge(self, ref: indexed.DirectedLink) -> int:
        return int(self.link_edges[ref.link, self._link_side(ref)])

    @cached_property
    def _edge_id_by_ref(self) -> Mapping[indexed.EdgeRef | _Egress, int]:
        return MappingProxyType({ref: i for i, ref in enumerate(self.edge_refs)})

    @cached_property
    def _egress_edges(self) -> dict[int, int]:
        return {
            ref.tail: edge
            for edge, ref in enumerate(self.edge_refs)
            if isinstance(ref, _Egress)
        }

    @cached_property
    def _private_edges(self) -> tuple[int, ...]:
        return tuple(
            i
            for i, ref in enumerate(self.edge_refs)
            if not isinstance(ref, indexed.DirectedLink)
        )

    @cached_property
    def _egress_nodes(self) -> dict[int, int]:
        targets = self.graph.edge_destinations()
        return {tail: int(targets[edge]) for tail, edge in self._egress_edges.items()}

    @cached_property
    def _physical_tail(self) -> dict[int, int]:
        return {end: tail for tail, end in self._egress_nodes.items()}

    @cached_property
    def _reported_costs(self) -> NDArray[np.int64]:
        costs = self.graph.edge_costs()
        if self._egress_edges:
            costs = costs.copy()
            costs[list(self._egress_edges.values())] = 0
        return costs


def _empty() -> Mapping:
    return MappingProxyType({})


@dataclass(frozen=True)
class NamedRoutes:
    """Declared routes, supports and weights, and their native forms on one graph."""

    route_specs: Mapping[str, RouteSpec] = field(default_factory=_empty)
    routes: Mapping[str, ngc.RouteDefinition] = field(default_factory=_empty)
    supports: Mapping[str, ngc.PredecessorDAG] = field(default_factory=_empty)
    weights: Mapping[str, tuple[int, ...]] = field(default_factory=_empty)
    tables: Mapping[str, WeightTable] = field(default_factory=_empty)

    def vector(self, name: str) -> tuple[int, ...]:
        """The named explicit edge weights."""
        if name not in self.weights:
            raise InputError(("routing", "edge_weights"), "unknown weights", name)
        return self.weights[name]


def _link_units(network, q):
    amounts = network.link_capacity.ravel()

    def scalar(i, value):
        return _capacity_units(value, q, network._capacity_path(*divmod(i, 2)))

    if amounts.dtype.kind == "f":
        if np.any(_capacity_outside_domain(amounts, q)):
            return np.fromiter(
                (scalar(i, value) for i, value in enumerate(amounts)),
                dtype=np.int64,
                count=len(amounts),
            ).reshape(-1, 2)
        return _capacity_array(amounts, q).reshape(-1, 2)
    binary, rows = [], []
    units = np.empty(len(amounts), dtype=np.int64)
    for i, value in enumerate(amounts):
        if _fits_float(value) and not _capacity_outside_domain(value, q):
            binary.append(value)
            rows.append(i)
        else:
            units[i] = scalar(i, value)
    if binary:
        units[rows] = _capacity_array(np.asarray(binary, dtype=np.float64), q)
    return units.reshape(-1, 2)


@dataclass(frozen=True)
class _ColumnInput:
    network: Network
    link_labels: tuple[str, ...] | None = None
    excluded_nodes: tuple[int, ...] = ()
    excluded_links: tuple[int, ...] = ()
    routing_domain_labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Ingress:
    owner: int
    sources: tuple[int, ...]
    offer: int | None = None
    pair: tuple[str, tuple[int, ...], int] | None = None
    tail: int | None = None

    @property
    def key(self) -> _PoolKey:
        return self.owner, self.tail


def _ingress_capacities(outgoing, ingresses):
    return [
        max(outgoing[source] + 1, pool.offer or 0)
        for pool in ingresses
        for source in pool.sources
    ]


def _check_graph_range(
    q, capsum, costsum, path, value=None, *, cost_path=("network", "link_metric")
):
    if costsum >= LIMIT:
        raise InputError(
            cost_path,
            "augmented cost sum must be below 2^62; use smaller costs",
            costsum,
        )
    if capsum >= LIMIT:
        raise _CapacitySumRangeError(
            path,
            "augmented capacity sum reaches the units bound (2^62 units); "
            "choose a coarser units.resolution",
            capsum if value is None else value,
            Fraction(q),
            capsum,
        )


def _check_augmented_range(q, physical, costs, ingress_units, path, value=None):
    """Check one graph, including all its private ingress attachments."""
    total = physical + sum(ingress_units)
    cost = costs + len(ingress_units)
    _check_graph_range(q, total, cost, path, value)
    return total, cost


def _compile_columns(
    columns, q, ingresses=(), *, path=("network", "link_capacity"), value=None
):
    network = columns.network
    original_names = tuple(network.node_names.tolist())
    public_nodes = tuple(
        sorted(
            range(len(original_names)),
            key=lambda i: (address_order(original_names[i]), original_names[i]),
        )
    )
    names = tuple(original_names[i] for i in public_nodes)
    inverse_nodes = np.argsort(np.asarray(public_nodes, dtype=np.intp))
    native_nodes = tuple(inverse_nodes.tolist())
    node_ids = {name: i for i, name in enumerate(names)}
    heads = {pool.key: len(names) + i for i, pool in enumerate(ingresses)}
    units = _link_units(network, q)
    attachments = [
        indexed.SyntheticIngress(pool.owner, source, pool.tail)
        for pool in ingresses
        for source in pool.sources
    ]
    extra = (
        _ingress_capacities(_outgoing(network, units), ingresses) if attachments else []
    )
    _check_augmented_range(
        q,
        sum(units.ravel().tolist()),
        sum(network.link_metric.ravel().tolist()),
        extra,
        path,
        value,
    )
    count = len(units)
    physical = 2 * count
    edge_count = physical + len(attachments)
    sources = np.empty(edge_count, dtype=np.int64)
    targets = np.empty_like(sources)
    capacities = np.empty_like(sources)
    costs = np.empty_like(sources)
    sources[:physical:2] = targets[1:physical:2] = inverse_nodes[network.link_source]
    targets[:physical:2] = sources[1:physical:2] = inverse_nodes[network.link_target]
    capacities[:physical] = units.ravel()
    costs[:physical] = network.link_metric.ravel()
    sources[physical:] = [heads[(edge.owner, edge.tail)] for edge in attachments]
    targets[physical:] = [native_nodes[edge.source] for edge in attachments]
    capacities[physical:] = extra
    costs[physical:] = 1
    # Links enter in the caller's order, so it breaks native ties between parallel links.
    graph = _graph(
        len(names) + len(heads), sources, targets, capacities, costs, q, physical
    )
    positions = graph.input_positions()
    inverse = np.empty(edge_count, dtype=np.int64)
    inverse[positions] = np.arange(edge_count, dtype=np.int64)
    link_edges = indexed._read_only(inverse[:physical].reshape(count, 2))
    refs = tuple(
        indexed.DirectedLink(i // 2, public_nodes[int(sources[i])])
        if i < physical
        else attachments[i - physical]
        for i in positions.tolist()
    )
    excluded_edges = np.concatenate(
        (
            link_edges[network.link_capacity == 0],
            link_edges[list(columns.excluded_links)].ravel(),
        )
    )
    disabled = graph.eligibility(
        excluded_nodes=tuple(native_nodes[n] for n in columns.excluded_nodes),
        excluded_edges=excluded_edges,
    )
    return _Topology(
        graph,
        names,
        MappingProxyType(node_ids),
        refs,
        link_edges,
        disabled,
        q,
        MappingProxyType(heads),
        tuple(ingresses),
        network.link_capacity,
        network.link_metric,
        network.link_source,
        network.link_target,
        columns.link_labels,
        tuple(
            indexed.RoutingDomain(
                tuple(native_nodes[n] for n in domain.nodes), domain.transit
            )
            for domain in network.routing_domains
        ),
        columns.routing_domain_labels,
        native_nodes,
        public_nodes,
    )


def _outgoing(network, units):
    outgoing = [0] * len(network.node_names)
    for a, b, (from_a, from_b) in zip(
        network.link_source.tolist(),
        network.link_target.tolist(),
        units.tolist(),
        strict=True,
    ):
        outgoing[a] += from_a
        outgoing[b] += from_b
    return outgoing


def case_capacity_units(topology, changes, *, use_ingress_offers=True):
    """Effective capacities, or their fixed floor before an offer is chosen."""
    graph = topology.graph
    healthy = graph.edge_capacity_units()
    if not changes and (
        use_ingress_offers or not any(pool.offer for pool in topology._ingresses)
    ):
        return healthy
    capacities = healthy.copy()
    for edge, units in changes:
        capacities[edge] = units
    if topology._ingresses:
        outgoing = [0] * len(topology.node_names)
        edges = topology.link_edges.ravel()
        for source, units in zip(
            graph.edge_sources()[edges],
            capacities[edges],
            strict=True,
        ):
            outgoing[topology._public_nodes[source]] += units
        offers = {
            pool.key: (pool.offer or 0) if use_ingress_offers else 0
            for pool in topology._ingresses
        }
        for edge in topology._private_edges:
            ref = topology.edge_refs[edge]
            if isinstance(ref, indexed.SyntheticIngress):
                capacities[edge] = max(
                    outgoing[ref.source] + 1, offers[(ref.owner, ref.tail)]
                )
    return capacities


def _egress_capacity_units(graph, capacities, egresses):
    incoming = np.zeros(graph.num_nodes(), dtype=np.int64)
    np.add.at(incoming, graph.edge_destinations(), capacities)
    # A delivery attachment cannot constrain flow or become a minimum cut.
    return incoming[list(egresses)] + 1


def _case_topology(topology, changes, metrics=(), egresses=()):
    graph = topology.graph
    order = topology._input_order
    native_capacities = case_capacity_units(topology, changes)
    costs = graph.edge_costs()
    if metrics:
        costs = costs.copy()
        for edge, metric in metrics:
            costs[edge] = metric
    sources, targets = graph.edge_sources()[order], graph.edge_destinations()[order]
    capacities, costs = native_capacities[order], costs[order]
    refs = tuple(topology.edge_refs[i] for i in order)
    if egresses:
        extra = _egress_capacity_units(graph, native_capacities, egresses)
        _check_graph_range(
            topology.q,
            sum(map(int, capacities)) + sum(map(int, extra)),
            sum(map(int, costs)) + len(egresses),
            ("cases", "last_resort", "nodes"),
        )
        sources = np.concatenate((sources, egresses))
        targets = np.concatenate(
            (targets, np.arange(graph.num_nodes(), graph.num_nodes() + len(egresses)))
        )
        capacities = np.concatenate((capacities, extra))
        costs = np.concatenate((costs, np.ones(len(egresses), dtype=np.int64)))
        refs += tuple(_Egress(tail) for tail in egresses)
    variant = _graph(
        graph.num_nodes() + len(egresses),
        sources,
        targets,
        capacities,
        costs,
        topology.q,
        2 * len(topology.link_edges),
    )
    positions = variant.input_positions()
    inverse = np.argsort(positions)
    disabled_inputs = np.flatnonzero(~topology.disabled.edge_allowed()[order])
    disabled = variant.eligibility(
        excluded_nodes=np.flatnonzero(~topology.disabled.node_allowed()),
        excluded_edges=inverse[disabled_inputs],
    )
    return replace(
        topology,
        graph=variant,
        disabled=disabled,
        edge_refs=tuple(refs[i] for i in positions),
        link_edges=indexed._read_only(
            inverse[graph.input_positions()[topology.link_edges]]
        ),
    )


def _intersect_exclusions(topology, nodes, edges) -> ngc.Eligibility:
    """Apply native exclusion IDs to the preparation's eligibility."""
    return ngc.Eligibility.intersect(
        topology.disabled,
        topology.graph.eligibility(excluded_nodes=nodes, excluded_edges=edges),
    )


def _graph(nodes, sources, targets, capacities, costs, q, physical):
    if len(sources) == physical:
        return ngc.Graph(nodes, sources, targets, capacities, costs, q)
    return ngc.Graph(
        nodes,
        sources,
        targets,
        capacities,
        costs,
        q,
        headroom_exempt_input_positions=range(physical, len(sources)),
    )
