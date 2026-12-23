"""Check the weights of shortest-path next hops in every case of a question."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import NamedTuple

import netgraph_core as ngc
import numpy as np

from ngraph._errors import InputPath
from ngraph.analysis.cases import case_groups
from ngraph.analysis.last_resort import ShortestRoutes, hop_prefixes, mark_mask
from ngraph.analysis.topology import _intersect_exclusions, _Topology
from ngraph.analysis.weights import WeightTable, first_unlisted, missing_weight
from ngraph.model.demand import DemandPolicy, ForwardingModel, ShortestPaths


class WeightedFlow(NamedTuple):
    """One shortest-path flow whose split reads a named weight table."""

    path: InputPath
    table: WeightTable
    routing: ngc.ShortestPaths
    sources: tuple[int, ...]
    targets: tuple[int, ...]
    barred: tuple[int, ...]
    excluded: tuple[int, ...]


def named_table(forwarding: DemandPolicy) -> str | None:
    """The table that shortest-path routers split by, if the forwarding names one."""
    routing = forwarding.routing
    return routing.edge_weights if isinstance(routing, ShortestPaths) else None


def roster_flows(roster) -> list[WeightedFlow]:
    """The flows of a roster that read a named table, in demand order."""
    ordinals = {
        parent.base_id: parent.declaration_ordinal
        for parent in roster._expansion_template
    }
    tables: dict[int, WeightTable] = {}
    flows = []
    for leaf, demand in zip(roster.leaves, roster._demands, strict=True):
        forwarding = leaf.forwarding
        name = named_table(forwarding)
        if name is None:
            continue
        assert isinstance(forwarding, ForwardingModel)
        if id(forwarding) not in tables:
            tables[id(forwarding)] = WeightTable(dict(forwarding.weights[name]))
        ordinal = ordinals[demand.base_id]
        flows.append(
            WeightedFlow(
                ("demands", roster.name, ordinal, "forwarding", "weights", name),
                tables[id(forwarding)],
                demand.config.routing,
                *demand._native_endpoints,
                *demand._restrictions,
            )
        )
    return flows


def check_next_hops(topology: _Topology, jobs, flows: Iterable[WeightedFlow]) -> None:
    """Refuse the first case in which a next hop has no weight.

    This runs before any case is solved, so the refusal names the same case
    for any worker count. It has no work to do when every router that lists
    weights lists all its links.
    """
    complete: dict[int, bool] = {}
    partial = []
    for flow in flows:
        key = id(flow.table)
        if key not in complete:
            complete[key] = flow.table.complete(topology)
        if not complete[key]:
            partial.append(flow)
    if not partial:
        return
    first = None
    # Only metrics, marks and removals move a next hop, not a capacity above zero.
    routed = tuple(job._replace(changes=()) for job in jobs)
    for current, group in case_groups(topology, routed):
        settings: dict[tuple, list] = {}
        for index, job in group:
            key = job.marks, job.mark_nodes, job.prefixes
            settings.setdefault(key, []).append((index, job))
        for members in settings.values():
            found = _first_unlisted_case(topology, current, members, partial)
            if found is not None and (first is None or found[0] < first[0]):
                first = found
    if first is not None:
        case, path, ref = first
        raise missing_weight(topology, path, ref, case)


def _first_unlisted_case(topology, current, members, flows):
    """Search the cases that differ only in what they remove, in order.

    A removal changes the next hops of a flow only if it takes a link from
    the flow's routes of least metric. Other flows keep the result they have
    with nothing removed.
    """
    graph = current.graph
    everyone = range(len(flows))
    if len(members) == 1:
        ((index, job),) = members
        for i, ref in _unlisted(topology, current, job, flows, everyone):
            return index, flows[i].path, ref
        return None
    starts, ends = graph.edge_sources(), graph.edge_destinations()
    users: dict[int, list[int]] = {}
    healthy = members[0][1]._replace(nodes=(), edges=())
    standing = dict(_unlisted(topology, current, healthy, flows, everyone, users))
    for index, job in members:
        removed = set(job.edges)
        if job.nodes:
            nodes = np.asarray(job.nodes)
            at = np.isin(starts, nodes) | np.isin(ends, nodes)
            removed.update(np.flatnonzero(at).tolist())
        moved = {i for edge in removed for i in users.get(edge, ())}
        kept = next(((i, ref) for i, ref in standing.items() if i not in moved), None)
        found = next(
            _unlisted(topology, current, job, flows, sorted(moved)),
            None,
        )
        if found is not None or kept is not None:
            i, ref = min(
                (item for item in (found, kept) if item is not None),
                key=lambda item: item[0],
            )
            return index, flows[i].path, ref
    return None


def _unlisted(topology, current, job, flows, positions, users=None):
    """Yield the flows that meet a next hop without a weight, with that hop.

    `users` collects, for each link, the flows with a route of least metric over it.
    """
    graph = current.graph
    mask = _intersect_exclusions(current, job.nodes, job.edges)
    marks = mark_mask(graph, mask, job.marks)
    searches: dict[tuple, ShortestRoutes] = {}
    candidates: dict[tuple, Mapping[int, Sequence[int]]] = {}
    chosen: dict[tuple, Mapping[int, Sequence[int]]] = {}
    ends = graph.edge_destinations()
    for position in positions:
        flow = flows[position]
        routing = flow.routing
        prefixes = hop_prefixes(routing, job.prefixes)
        key = flow.targets, prefixes, flow.barred, flow.excluded
        if key not in searches:
            excluded = flow.excluded
            if current is not topology:
                excluded = tuple(
                    current._edge_id_by_ref[topology.edge_refs[edge]]
                    for edge in excluded
                )
            searches[key] = ShortestRoutes(
                graph,
                current._routing_mask(mask, flow.barred, excluded),
                marks,
                flow.targets,
                prefixes,
                job.mark_nodes,
            )
        choice = key, routing.tie_break, routing.multipath, routing.parallel_edges
        if choice not in chosen:
            chosen[choice] = searches[key].next_hops(routing)
        if users is not None:
            if key not in candidates:
                candidates[key] = searches[key].candidates()
            for edge in _reached(candidates[key], flow.sources, flow.targets, ends):
                users.setdefault(edge, []).append(position)
        ref = first_unlisted(
            current, flow.table, flow.sources, flow.targets, chosen[choice]
        )
        if ref is not None:
            yield position, ref


def _reached(hops, sources, targets, ends):
    """The links of `hops` on a way from the sources."""
    frontier = list(sources)
    seen = set(frontier)
    for node in frontier:
        if node in targets:
            continue
        for edge in hops.get(node, ()):
            yield edge
            end = int(ends[edge])
            if end not in seen:
                seen.add(end)
                frontier.append(end)
