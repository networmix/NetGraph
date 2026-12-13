"""Ordered, caller-supplied changes to the routing and delivery cases."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from numbers import Integral
from typing import NamedTuple

import numpy as np

from ngraph._errors import InputError, InputPath, InputTypeError
from ngraph.analysis.topology import (
    _case_topology,
    _check_graph_range,
    _egress_capacity_units,
    _Topology,
    case_capacity_units,
)
from ngraph.analysis.units import _capacity_units
from ngraph.model._typed_network import DirectedLink, SyntheticIngress
from ngraph.model.elements import Elements, _is_sequence, own_sequence
from ngraph.results import FailureCase, PoolHead
from ngraph.utils.values import Number, frozen_dict, integer, physical_amount


@dataclass(frozen=True)
class Case:
    """Exclude physical elements, reduce capacities or change routing preferences.

    A link key changes both directions. A DirectedLink key changes just that
    direction. A direction cannot be named twice in one mapping.
    Hop-by-hop shortest paths add prefix metrics only at the destination.
    A node in last_resort marks its prefix; directions are marked separately.
    """

    nodes: Sequence[int] = ()
    links: Sequence[int] = ()
    edges: Sequence[DirectedLink] = ()
    capacities: Mapping[int | DirectedLink, Number] = field(
        default_factory=frozen_dict, hash=False
    )
    metrics: Mapping[int | DirectedLink, int] = field(
        default_factory=frozen_dict, hash=False
    )
    last_resort: Elements = Elements()
    prefix_metrics: Mapping[int, int] = field(default_factory=frozen_dict, hash=False)

    def __post_init__(self) -> None:
        for name in ("nodes", "links", "edges"):
            object.__setattr__(self, name, own_sequence(getattr(self, name)))
        for name in ("capacities", "metrics", "prefix_metrics"):
            values = getattr(self, name)
            if isinstance(values, Mapping):
                object.__setattr__(self, name, frozen_dict(values))


def _checked_elements(
    case: Case | Elements, path: InputPath, *, subject: str = "a case"
) -> None:
    for name, kind in (
        ("nodes", int),
        ("links", int),
        ("edges", DirectedLink),
    ):
        entries = getattr(case, name)
        if not _is_sequence(entries):
            raise InputTypeError((*path, name), "expected a sequence", entries)
        for index, entry in enumerate(entries):
            if isinstance(entry, (PoolHead, SyntheticIngress)):
                raise InputTypeError(
                    (*path, name, index),
                    f"{subject} names physical elements, not synthetic pool elements; name the physical source node",
                    entry,
                )
            valid = (
                isinstance(entry, (int, np.integer))
                and not isinstance(entry, (bool, np.bool_, np.timedelta64))
                if kind is int
                else isinstance(entry, kind)
            )
            if not valid:
                raise InputTypeError(
                    (*path, name, index), f"expected {kind.__name__}", entry
                )


def _checked_fields(case: Case, path: tuple[str | int, ...]) -> None:
    _checked_elements(case, path)
    if not isinstance(case.last_resort, Elements):
        raise InputTypeError(
            (*path, "last_resort"), "expected Elements", case.last_resort
        )
    _checked_elements(case.last_resort, (*path, "last_resort"))
    for name in ("capacities", "metrics"):
        values = getattr(case, name)
        if not isinstance(values, Mapping):
            raise InputTypeError((*path, name), "expected a mapping", values)
        for key in values:
            if isinstance(key, bool) or not isinstance(key, (Integral, DirectedLink)):
                raise InputTypeError(
                    (*path, name), "a case names physical elements", key
                )
    if not isinstance(case.prefix_metrics, Mapping):
        raise InputTypeError(
            (*path, "prefix_metrics"), "expected a mapping", case.prefix_metrics
        )
    for node in case.prefix_metrics:
        if isinstance(node, bool) or not isinstance(node, Integral):
            raise InputTypeError(
                (*path, "prefix_metrics"), "a case names physical nodes", node
            )


def _references(entries, lookup, path, name):
    for index, entry in enumerate(entries):
        try:
            value = int(entry) if isinstance(entry, np.integer) else entry
            yield lookup(value)
        except KeyError:
            raise InputError((*path, index), f"unknown {name}", entry) from None
        except InputError as error:
            raise InputError(
                (*path, index, *error.path), error.reason, error.value
            ) from error


def element_ids(
    topology: _Topology, elements: Case | Elements, path: InputPath
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Bind public element indices on this graph."""

    def node_id(node: int) -> int:
        if not 0 <= node < len(topology.node_names):
            raise KeyError(node)
        return topology._native_nodes[node]

    def link_edges(link: int):
        if not 0 <= link < len(topology.link_edges):
            raise KeyError(link)
        return topology.link_edges[link].tolist()

    nodes = tuple(_references(elements.nodes, node_id, (*path, "nodes"), "node"))
    links = _references(elements.links, link_edges, (*path, "links"), "link")
    edges = (
        *(edge for pair in links for edge in pair),
        *_references(elements.edges, topology._directed_edge, (*path, "edges"), "edge"),
    )
    return nodes, edges


_CapacityChanges = tuple[tuple[int, int], ...]


class _ResolvedCase(NamedTuple):
    record: FailureCase
    nodes: tuple[int, ...]
    edges: tuple[int, ...]
    changes: _CapacityChanges = ()
    metrics: _CapacityChanges = ()
    marks: tuple[int, ...] = ()
    mark_nodes: tuple[int, ...] = ()
    prefixes: tuple[tuple[int, int], ...] = ()


def _mapping(link_count, link_side, values, path):
    seen = set()
    for key, value in values.items():
        direction = isinstance(key, DirectedLink)
        link = key.link if direction else int(key)
        location = (*path, link, key.from_) if direction else (*path, link)
        if not 0 <= link < link_count:
            raise InputError(location, "unknown link", key)
        if direction:
            try:
                sides = (link_side(key),)
            except InputError as error:
                raise InputError(location, error.reason, error.value) from error
        else:
            sides = (0, 1)
        if any((link, side) in seen for side in sides):
            raise InputError(location, "direction already has an override", key)
        seen.update((link, side) for side in sides)
        yield location, link, sides, value


def _case_egresses(marked, terminal_pools):
    marked = set(marked)
    return (
        tuple(
            sorted(
                {
                    tail
                    for pool in terminal_pools
                    if not marked.isdisjoint(pool)
                    for tail in pool
                }
            )
        )
        if marked
        else ()
    )


def _check_case_graph_ranges(
    topology, case_graphs, changes, metric_delta, marked, path, *, use_ingress_offers
):
    """Check all variants of this case before reading any later case."""
    for graph, terminal_pools in case_graphs:
        egresses = _case_egresses(marked, terminal_pools)
        if not metric_delta and not egresses:
            continue
        total_cost = graph._cost_sum + metric_delta + len(egresses)
        capacity = 0
        if egresses:
            # Base graphs share the physical edges, but a private attachment can
            # change their native indices. Convert via the physical identities.
            overrides = (
                tuple(changes.items())
                if graph is topology
                else tuple(
                    (graph._edge_id_by_ref[topology.edge_refs[edge]], amount)
                    for edge, amount in changes.items()
                )
            )
            units = case_capacity_units(
                graph, overrides, use_ingress_offers=use_ingress_offers
            )
            incoming = _egress_capacity_units(graph.graph, units, egresses)
            capacity = sum(units.tolist()) + sum(incoming.tolist())
        _check_graph_range(
            topology.q,
            capacity,
            total_cost,
            (*path, "last_resort", "nodes"),
            cost_path=(*path, "metrics"),
        )


def case_groups(topology, cases, terminal_pools=(), *, variant_for=None):
    """Yield one topology at a time, with any private TE delivery endpoints."""
    groups = {}
    for index, job in enumerate(cases):
        egresses = _case_egresses(job.mark_nodes, terminal_pools)
        groups.setdefault((job.changes, job.metrics, egresses), []).append((index, job))
    for (changes, metrics, egresses), jobs in groups.items():
        current = topology
        if changes or metrics or egresses:
            if variant_for is not None:
                current = variant_for(topology, changes, metrics, egresses=egresses)
            elif egresses:
                current = _case_topology(topology, changes, metrics, egresses=egresses)
            else:
                current = _case_topology(topology, changes, metrics)
        if metrics or egresses:

            def remap(edges, ids=current._edge_id_by_ref):
                return tuple(ids[topology.edge_refs[edge]] for edge in edges)

            jobs = [
                (
                    i,
                    job._replace(edges=remap(job.edges), marks=remap(job.marks)),
                )
                for i, job in jobs
            ]
        yield current, jobs
        del current


def check_case_sequence(cases: object) -> None:
    if not _is_sequence(cases):
        raise InputTypeError(("cases",), "expected a sequence of Case", cases)


def resolve_cases(
    topology: _Topology,
    cases: Sequence[Case],
    *,
    replay: bool = False,
    include_masked_changes: bool = False,
    pinned_residuals: Sequence[tuple[str, Sequence[Sequence[int]]]] = (),
    root: InputPath = ("cases",),
    case_graphs: Sequence[tuple[_Topology, Sequence[tuple[int, ...]]]] | None = None,
    use_ingress_offers: bool = True,
    finish_replay_case: Callable[[int, _ResolvedCase], _ResolvedCase] | None = None,
) -> tuple[_ResolvedCase, ...]:
    """Validate each case before reading the next and resolve its native IDs."""
    check_case_sequence(cases)
    resolved: list[_ResolvedCase] = []
    if not case_graphs:
        case_graphs = ((topology, ()),)

    for index, case in enumerate(cases):
        path = (*root, index)
        if not isinstance(case, Case):
            raise InputTypeError(path, "expected Case", case)
        _checked_fields(case, path)
        nodes, edges = element_ids(topology, case, path)
        graph = topology.graph
        changes = {}
        blocked = set(edges)
        if case.capacities:
            healthy = graph.edge_capacity_units()
            allowed = topology.disabled.edge_allowed()
            sources, targets = graph.edge_sources(), graph.edge_destinations()
            for at, link, sides, raw in _mapping(
                len(topology.link_edges),
                topology._link_side,
                case.capacities,
                (*path, "capacities"),
            ):
                amount = physical_amount(raw, at)
                for side in sides:
                    previous = topology._link_capacity[link, side]
                    # Do not let NumPy narrow a wide integer override to
                    # the stored float's precision before ordering them.
                    if isinstance(previous, np.generic):
                        previous = previous.item()
                    if amount > previous:
                        raise InputError(
                            at, "capacity exceeds the prepared link capacity", raw
                        )
                    edge = int(topology.link_edges[link, side])
                    units = _capacity_units(amount, topology.q, at)
                    for demand, snapshot in pinned_residuals:
                        if units < snapshot[link][side]:
                            raise InputError(
                                at,
                                f"below the residual snapshot of demand {demand}",
                                raw,
                            )
                    if units != healthy[edge] and (
                        include_masked_changes
                        or bool(topology.pool_heads)
                        or (
                            allowed[edge]
                            and edge not in blocked
                            and sources[edge] not in nodes
                            and targets[edge] not in nodes
                        )
                    ):
                        changes[edge] = units
                    if amount == 0 and not replay:
                        blocked.add(edge)
        metrics = {}
        metric_delta = 0
        if case.metrics:
            if replay:
                raise InputError(
                    (*path, "metrics"),
                    "an installed forwarding does not route again",
                    case.metrics,
                )
            ordinary = graph.edge_costs()
            for at, link, sides, raw in _mapping(
                len(topology.link_edges),
                topology._link_side,
                case.metrics,
                (*path, "metrics"),
            ):
                value = integer(raw, at, minimum=1, maximum=1 << 62)
                for side in sides:
                    edge = int(topology.link_edges[link, side])
                    if ordinary[edge] != value:
                        metrics[edge] = value
            metric_delta = sum(
                value - int(ordinary[edge]) for edge, value in metrics.items()
            )
        mark_nodes, mark_edges = element_ids(
            topology, case.last_resort, (*path, "last_resort")
        )
        if metric_delta or mark_nodes:
            _check_case_graph_ranges(
                topology,
                case_graphs,
                changes,
                metric_delta,
                mark_nodes,
                path,
                use_ingress_offers=use_ingress_offers,
            )
        marks = set(mark_edges)
        if mark_nodes or marks:
            if replay:
                raise InputError(
                    (*path, "last_resort"),
                    "an installed forwarding does not route again",
                    case.last_resort,
                )
        prefixes = {}
        if case.prefix_metrics:
            if replay:
                raise InputError(
                    (*path, "prefix_metrics"),
                    "an installed forwarding does not route again",
                    case.prefix_metrics,
                )
            for node, raw in case.prefix_metrics.items():
                at = (*path, "prefix_metrics", node)
                if not 0 <= node < len(topology.node_names):
                    raise InputError(at, "unknown node", node)
                prefixes[topology._native_nodes[int(node)]] = integer(
                    raw, at, minimum=1, maximum=1 << 62
                )
        kind = (
            "failure"
            if nodes
            or edges
            or case.capacities
            or case.metrics
            or mark_nodes
            or marks
            or prefixes
            else "baseline"
        )
        record = FailureCase(f"case-{index:06d}", kind, case)
        job = _ResolvedCase(
            record,
            nodes,
            tuple(sorted(blocked)),
            tuple(sorted(changes.items())),
            tuple(sorted(metrics.items())),
            tuple(sorted(marks)),
            tuple(sorted(set(mark_nodes))),
            tuple(sorted(prefixes.items())),
        )
        if finish_replay_case is not None:
            job = finish_replay_case(index, job)
        resolved.append(job)
    return tuple(resolved)


def has_exclusions(cases: Sequence[Case]) -> bool:
    """Whether the question asks for failure states on a nonempty exclusion."""
    return _is_sequence(cases) and any(
        isinstance(case, Case)
        and any(
            _is_sequence(entries) and len(entries) > 0
            for entries in (case.nodes, case.links, case.edges)
        )
        for case in cases
    )
