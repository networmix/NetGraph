"""Tell whether the controllers of a case can settle in more than one state.

The controller of a connected part of an AS lays its LSPs from what comes to their
heads, and from the older traffic beside them. Its earlier LSPs are not an input. They
matter only if traffic that they carry, or push off a full link, changes what comes to
its heads later on. If no part has such a way back to itself, the parts settle one after
the other, each from inputs that no longer change, and there is one state for every
order of events.

Older priorities never depend on younger ones, so a way back stays in one priority. Of
the traffic only the losses count: a link with room for all that can ever come to it
passes on what it gets, whatever the LSPs are.
"""

from collections import defaultdict
from collections.abc import Hashable, Iterable, Sequence

from netlab_sim.bgp import highest_averages

from ngraph.frontend._bgp_sharing import Row

_Edge = tuple[int, int]
_Leg = tuple[int, _Edge | None, int, int]
"""The router that sends, the link or None for LSPs, the next router and the most units."""


def _most(row: Row) -> list[_Leg]:
    """The most units of a demand on each leg: what it sends there without any loss.

    Fewer units at a router never give a leg more, so losses cannot exceed this.
    """
    units = defaultdict(int, {row.source: row.units})
    legs = []
    for node, ways in row.order:
        if not ways or not units[node]:
            continue
        shares = highest_averages(units[node], [weight for *_, weight in ways])
        for (peer, wire, _), n in zip(ways, shares, strict=True):
            if n:
                legs.append((node, (wire, node) if wire >= 0 else None, peer, n))
                units[peer] += n
    return legs


def _reach(start: Hashable, after: dict[Hashable, set[Hashable]]) -> set[Hashable]:
    """All that depends on `start`, and `start` only if it depends on itself."""
    found: set[Hashable] = set()
    pending = [start]
    while pending:
        for one in after.get(pending.pop(), ()):
            if one not in found:
                found.add(one)
                pending.append(one)
    return found


def parts_with_a_way_back(
    routes, rows: Sequence[Row], groups: Iterable[Sequence[int]]
) -> tuple[Sequence[int], tuple[int, ...]] | None:
    """The first priority whose LSPs can change their own inputs.

    `groups` has the rows of each priority, older ones first. Return the rows of the
    priority and one router of each part of an AS that is on such a way.
    """
    asn = routes.plan.asn
    plain: dict[_Edge, int] = defaultdict(int)
    inside: dict[int, int] = defaultdict(int)
    """The most units of these and all older priorities on a link and in the LSPs of a part."""

    def part(node: int) -> int:
        return routes.parts[node][0][0]

    def full(edge: _Edge) -> bool:
        """Whether a link can lose traffic. Any LSP of its part may use it."""
        wire, node = edge
        own = asn[node] == asn[routes.end[edge]]
        most = plain.get(edge, 0) + (inside.get(part(node), 0) if own else 0)
        return edge in routes.blocked or most > routes.capacity[edge]

    def loses(place: int | _Edge) -> bool:
        if isinstance(place, tuple):
            return full(place)
        members, _, wires, layout = routes.parts[place]
        return any(
            full((wire, members[end]))
            for wire, (a, b, _, _, *capacity) in zip(wires, layout, strict=True)
            for end in (a, b)
            if all(capacity) or (wire, members[end]) in plain
        )

    for indices in groups:
        ways = [_most(rows[i]) for i in indices]
        laid = set()
        for legs in ways:
            for node, edge, _, units in legs:
                if edge is None:
                    laid.add(part(node))
                    inside[part(node)] += units
                else:
                    plain[edge] += units
        if not laid:
            continue
        lossy: dict[int | _Edge, bool] = {}
        after: dict[Hashable, set[Hashable]] = defaultdict(set)
        for legs in ways:
            # The last places where the demand can have lost traffic, by router.
            before: dict[int, set[int | _Edge]] = defaultdict(set)
            for node, edge, peer, _ in legs:
                last = before[node]
                place = part(node) if edge is None else edge
                if edge is None:
                    for one in last:
                        after[one].add(("lsps", place))
                elif asn[node] == asn[peer] and part(node) in laid:
                    place = part(node)
                if place not in lossy:
                    lossy[place] = loses(place)
                if lossy[place]:
                    for one in last:
                        after[one].add(place)
                    last = {place}
                before[peer] |= last
        for one in laid:
            if lossy[one]:
                after["lsps", one].add(one)
        reach = {one: _reach(("lsps", one), after) for one in laid}
        for one in sorted(laid):
            if ("lsps", one) in reach[one]:
                return indices, tuple(
                    other
                    for other in sorted(laid)
                    if ("lsps", other) in reach[one] and ("lsps", one) in reach[other]
                )
    return None
