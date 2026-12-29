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

An LSP visits no router twice. So it crosses a link without a way around it in one
direction only, and where links form rings, it never comes back to the router at which
it entered them, nor leaves again the one at which it goes on.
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


class _Blocks:
    """The blocks of a part of an AS: the largest sets of links in which any two are on a ring.

    A link that is on no ring is a block of its own. Blocks meet in single routers and
    form a tree, so the paths between two routers all cross the same blocks, and enter
    and leave each of them at the same routers.
    """

    def __init__(self, links: Iterable[_Edge]) -> None:
        beside: dict[int, set[int]] = defaultdict(set)
        for a, b in links:
            beside[a].add(b)
            beside[b].add(a)
        root = min(beside)
        self.order = {root: 0}
        above = {}
        pending = [(root, iter(sorted(beside[root])))]
        while pending:
            node, rest = pending[-1]
            for peer in rest:
                if peer not in self.order:
                    self.order[peer] = len(self.order)
                    above[peer] = node
                    pending.append((peer, iter(sorted(beside[peer]))))
                    break
            else:
                pending.pop()
        # The first router of the search that a router reaches without the one above it.
        first = {n: min(self.order[peer] for peer in beside[n]) for n in self.order}
        for node in reversed(self.order):
            if node != root:
                first[above[node]] = min(first[above[node]], first[node])
        self.block: dict[int, int] = {}
        """The block that joins a router to the one above it, by the router that opens it."""
        self.top: dict[int, int] = {}
        for node, up in above.items():
            opens = first[node] >= self.order[up]
            self.block[node] = node if opens else self.block[up]
            if opens:
                self.top[node] = up

    def of(self, a: int, b: int) -> int:
        """The block of a link."""
        return self.block[max(a, b, key=self.order.__getitem__)]

    def crossed(self, head: int, tail: int) -> list[tuple[int, int, int]]:
        """Each block between two routers, with the routers where paths enter and leave it."""

        def climb(node: int) -> list[tuple[int, int]]:
            steps = []
            while node in self.block:
                steps.append((self.block[node], node))
                node = self.top[self.block[node]]
            return steps

        up, down = climb(head), climb(tail)
        while up and down and up[-1] == down[-1]:
            up.pop()
            down.pop()
        found = []
        if up and down and up[-1][0] == down[-1][0]:
            (block, enter), (_, leave) = up.pop(), down.pop()
            found.append((block, enter, leave))
        found += ((block, node, self.top[block]) for block, node in up)
        found += ((block, self.top[block], node) for block, node in down)
        return found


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
    """The most units of these and all older priorities on a link, outside LSPs."""
    inside: dict[tuple[int, int | None, int | None], int] = defaultdict(int)
    """The same in the LSPs that cross a block: all, by entry, by exit and by both."""
    blocks: dict[int, _Blocks] = {}

    def part(node: int) -> int:
        return routes.parts[node][0][0]

    def full(edge: _Edge) -> bool:
        """Whether a link can lose traffic. Any LSP that can use it may do so."""
        _, node = edge
        peer = routes.end[edge]
        most = plain.get(edge, 0)
        if asn[node] == asn[peer] and part(node) in blocks:
            block = blocks[part(node)].of(node, peer)
            most += inside.get((block, None, None), 0)
            most -= inside.get((block, peer, None), 0)
            most -= inside.get((block, None, node), 0)
            most += inside.get((block, peer, node), 0)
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
            for node, edge, peer, units in legs:
                if edge is None:
                    place = part(node)
                    laid.add(place)
                    if place not in blocks:
                        members, _, _, layout = routes.parts[place]
                        blocks[place] = _Blocks(
                            (members[a], members[b]) for a, b, *_ in layout
                        )
                    for block, enter, leave in blocks[place].crossed(node, peer):
                        for key in (
                            (block, None, None),
                            (block, enter, None),
                            (block, None, leave),
                            (block, enter, leave),
                        ):
                            inside[key] += units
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
