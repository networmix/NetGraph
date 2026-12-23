"""Weight tables, and the next hops that need a value in one."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

import netgraph_core as ngc

from ngraph._errors import InputPath, _MissingWeightRefusal
from ngraph.analysis.topology import _Topology
from ngraph.model._typed_network import DirectedLink


@dataclass(frozen=True)
class WeightTable:
    """The written weights, and the routers that wrote any."""

    listed: Mapping[DirectedLink, int]
    routers: frozenset[int] = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "routers", frozenset(ref.from_ for ref in self.listed))

    def weight(self, ref) -> int | None:
        """The weight of a direction, or None where its router must write one."""
        if not isinstance(ref, DirectedLink) or ref.from_ not in self.routers:
            return 1
        return self.listed.get(ref)

    def complete(self, topology: _Topology) -> bool:
        return all(self.weight(ref) is not None for ref in topology.edge_refs)


def first_unlisted(
    topology: _Topology,
    table: WeightTable,
    sources: Iterable[int],
    targets: Collection[int],
    hops: Mapping[int, Sequence[int]],
) -> DirectedLink | None:
    """Find a next hop without a weight at a router the traffic reaches."""
    refs, ends = topology.edge_refs, topology.graph.edge_destinations()
    frontier = list(sources)
    seen = set(frontier)
    for node in frontier:
        if node in targets:
            continue
        members = []
        for edge in hops.get(node, ()):
            ref = refs[edge]
            members.append((getattr(ref, "link", -1), ref, int(ends[edge])))
        for _, ref, end in sorted(members, key=lambda member: member[0]):
            weight = table.weight(ref)
            if weight is None:
                return ref
            if weight and end not in seen:
                seen.add(end)
                frontier.append(end)
    return None


def missing_weight(
    topology: _Topology, path: InputPath, ref: DirectedLink, case: int | None = None
) -> _MissingWeightRefusal:
    return _MissingWeightRefusal(
        path,
        str(topology._public_names[ref.from_]),
        topology._link_label(ref.link),
        ref,
        case,
    )


def check_support(
    topology: _Topology,
    table: WeightTable,
    name: str,
    head: int,
    targets: Collection[int],
    dag: ngc.PredecessorDAG,
) -> None:
    """Refuse a support that splits over a link its router gives no weight.

    A support is written out, so its next hops need no search and no case.
    """
    starts, ends = topology.graph.edge_sources(), topology.graph.edge_destinations()
    edges = [int(edge) for edge in dag.via_edges()]
    incoming: dict[int, list[int]] = {}
    for edge in edges:
        incoming.setdefault(int(ends[edge]), []).append(int(starts[edge]))
    reaching = set(targets)
    pending = list(targets)
    while pending:
        for node in incoming.get(pending.pop(), ()):
            if node not in reaching:
                reaching.add(node)
                pending.append(node)
    hops: dict[int, list[int]] = {}
    for edge in edges:
        if int(ends[edge]) in reaching:
            hops.setdefault(int(starts[edge]), []).append(edge)
    ref = first_unlisted(topology, table, (head,), targets, hops)
    if ref is not None:
        raise missing_weight(topology, ("weights", name), ref)
