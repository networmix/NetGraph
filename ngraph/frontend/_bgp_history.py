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

An LSP takes the cheapest path with room for its share. So where the most that can come
to a direction fits, that direction never turns an LSP away, and an LSP never takes a
path that costs more than its cheapest one over such directions. The directions that
can be full follow from this one after the other, whatever has been laid before.

Heads take new LSPs at different times, so old and new ones carry traffic side by side.
The bound holds for every such mixture: it counts all traffic of a head and a tail on
each direction that any of their LSPs can ever use, not on the paths of one laying.

An LSP visits no router twice either. So it crosses a link without a way around it in
one direction only, and where links form rings, it never comes back to the router at
which it entered them, nor leaves again the one at which it goes on.
"""

from collections import defaultdict
from collections.abc import Callable, Collection, Hashable, Iterable, Mapping, Sequence

import numpy as np
from netlab_sim.bgp import highest_averages

from ngraph.frontend._bgp_sharing import Row

_Edge = tuple[int, int]
_Leg = tuple[int, _Edge | None, int, int]
"""The router that sends, the link or None for LSPs, the next router and the most units."""


def _whole(values: Sequence[int] | Sequence[Sequence[int]], most: int) -> np.ndarray:
    """An array that holds these numbers, and sums of them up to `most`, exactly."""
    return np.array(values, np.int64 if most < 2**63 else object)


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


def _blocks(links: Sequence[_Edge]) -> list[int]:
    """The block of each link: links are in one block if some ring has them both."""
    beside: dict[int, set[int]] = defaultdict(set)
    for a, b in links:
        beside[a].add(b)
        beside[b].add(a)
    order: dict[int, int] = {}
    above: dict[int, int] = {}
    for root in sorted(beside):
        if root in order:
            continue
        order[root] = len(order)
        pending = [(root, iter(sorted(beside[root])))]
        while pending:
            node, rest = pending[-1]
            for peer in rest:
                if peer not in order:
                    order[peer] = len(order)
                    above[peer] = node
                    pending.append((peer, iter(sorted(beside[peer]))))
                    break
            else:
                pending.pop()
    # The first router of the search that a router reaches without the one above it.
    first = {n: min(order[peer] for peer in beside[n]) for n in order}
    for node in reversed(order):
        if node in above:
            first[above[node]] = min(first[above[node]], first[node])
    block: dict[int, int] = {}
    for node, up in above.items():
        block[node] = node if first[node] >= order[up] else block[up]
    return [block[max(link, key=order.__getitem__)] for link in links]


class Part:
    """The directions on which the controller of a connected part of an AS lays LSPs."""

    def __init__(self, igp, size: int, layout: Sequence[Sequence[int]]) -> None:
        self._igp, self._size = igp, size
        links = [(i, *link) for i, link in enumerate(layout) if all(link[4:])]
        self.edges = [(i, end) for i, a, b, *_ in links for end in (a, b)]
        """The number of the link in the layout, and the router that sends."""
        self.capacity = [c for link in links for c in link[5:]]
        # Parallel links of equal cost are the same step of a path.
        same: dict[tuple[int, int, int, int], int] = {}
        numbers = [
            same.setdefault((a, b, ab, ba), len(same)) for _, a, b, ab, ba, *_ in links
        ]
        self._steps = np.array([2 * n + end for n in numbers for end in (0, 1)], int)
        """The step that a direction belongs to."""
        self._links = list(same)
        costs = [cost for link in same for cost in link[2:]]
        self._none = sum(costs) + 1
        """A distance that no path has. It stands for no path at all."""
        far = self._distances(set())
        starts = np.array([n for a, b, *_ in same for n in (a, b)], int)
        ends = np.array([n for a, b, *_ in same for n in (b, a)], int)
        # The router of its block through which each router comes to a step.
        gates = np.empty((size, len(costs)), int)
        block = np.repeat(_blocks([(a, b) for a, b, *_ in same]), 2)
        for one in np.unique(block):
            inside = np.unique(starts[block == one])
            gates[:, block == one] = inside[far[:, inside].argmin(axis=1)][:, None]
        self._enter = np.where(gates == ends, -1, gates)
        """The gate of each head for each step, and -1 if the step comes back to it."""
        self._leave = np.where(gates == starts, -1, gates)
        """The gate of each tail for each step, and -1 if the step starts there."""
        self._up_to = far[:, starts] + _whole(costs, 3 * self._none)
        """The cost from each head to the end of each step."""
        self._from = far[ends].T
        """The cost from the end of each step to each tail."""

    def _distances(self, closed: Collection[int]) -> np.ndarray:
        """The distance between any two routers over the steps that are not closed."""
        links = tuple(
            (a, b, 0 if 2 * i in closed else ab, 0 if 2 * i + 1 in closed else ba)
            for i, (a, b, ab, ba) in enumerate(self._links)
        )
        far = [
            [costs.get(i, self._none) for i in range(self._size)]
            for costs, _ in self._igp(self._size, links)
        ]
        return _whole(far, 3 * self._none)

    def fill(
        self, beside: Sequence[int], pairs: Mapping[_Edge, int]
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """The most that LSPs can bring to each direction, whatever was laid before.

        `beside` is the most that others bring there, and `pairs` has the most that
        comes to the LSPs of a head and a tail. The second result tells which
        directions can be full, and the third by pair and direction which ones an LSP
        can use.
        """
        heads, tails = np.array(list(pairs), int).T
        total = sum(pairs.values())
        units = _whole(list(pairs.values()), total)
        room = [c - n for c, n in zip(self.capacity, beside, strict=True)]
        # No direction can get more than the total.
        room = np.array([min(max(n, -1), total) for n in room], units.dtype)
        enter, leave = self._enter[heads], self._leave[tails]
        some = (enter != leave) & (enter >= 0) & (leave >= 0)
        costs = self._up_to[heads] + self._from[tails]
        closed = np.zeros(len(room), bool)
        while True:
            shut = set(range(len(costs[0]))) - set(self._steps[~closed].tolist())
            # Without a path over the open directions, any path will do.
            longest = self._distances(shut)[heads, tails]
            used = some & (costs <= longest[:, None]).astype(bool)
            most = (units @ used)[self._steps]
            now = (most > room).astype(bool)
            if (now == closed).all():
                return most, closed, used[:, self._steps]
            closed |= now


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


def _ways_back(
    ways: Iterable[Sequence[_Leg]],
    place: Callable[[int, _Edge | None, int], int | _Edge],
    loses: Callable[[int, _Edge | None, int], bool],
) -> list[tuple[int, ...]]:
    """The sets of parts whose LSPs can change the inputs of each other.

    `place` tells where a leg can lose traffic, a part with LSPs or a link outside of
    them, and `loses` whether it can.
    """
    laid = {
        part
        for legs in ways
        for node, edge, peer, _ in legs
        if edge is None and isinstance(part := place(node, edge, peer), int)
    }
    after: dict[Hashable, set[Hashable]] = defaultdict(set)
    for one in laid:
        after["lsps", one].add(one)
    for legs in ways:
        # The last places where the demand can have lost traffic, by router.
        before: dict[int, set[int | _Edge]] = defaultdict(set)
        for node, edge, peer, _ in legs:
            last = before[node]
            here = place(node, edge, peer)
            if edge is None:
                for one in last:
                    after[one].add(("lsps", here))
            if loses(node, edge, peer):
                for one in last:
                    after[one].add(here)
                last = {here}
            before[peer] |= last
    reach = {one: _reach(("lsps", one), after) for one in laid}
    return [
        tuple(
            other
            for other in sorted(laid)
            if ("lsps", other) in reach[one] and ("lsps", one) in reach[other]
        )
        for one in sorted(laid)
        if ("lsps", one) in reach[one]
    ]


def parts_with_a_way_back(
    routes, rows: Sequence[Row], groups: Iterable[Sequence[int]]
) -> tuple[Sequence[int], tuple[int, ...]] | None:
    """The first priority whose LSPs can change their own inputs.

    `groups` has the rows of each priority, older ones first. Return the rows of the
    priority and one router of each part of an AS that is on such a way.
    """
    asn = routes.plan.asn
    classes = []
    doubtful = False
    """Whether there is a way back if traffic can be lost everywhere."""
    for indices in groups:
        ways = [_most(rows[i]) for i in indices]
        laid = {
            routes.parts[node][0][0]
            for legs in ways
            for node, edge, *_ in legs
            if edge is None
        }

        def place(node: int, edge: _Edge | None, peer: int, laid=laid) -> int | _Edge:
            if asn[node] == asn[peer]:
                part = routes.parts[node][0][0]
                if edge is None or part in laid:
                    return part
            assert edge is not None
            return edge

        doubtful = doubtful or bool(_ways_back(ways, place, lambda *_: True))
        classes.append((indices, ways, place))
    if not doubtful:
        return None

    most: dict[_Edge, int] = defaultdict(int)
    """The most units of these and all older priorities on a link."""
    for indices, ways, place in classes:
        pairs: dict[int, dict[_Edge, int]] = defaultdict(lambda: defaultdict(int))
        for legs in ways:
            for node, edge, peer, units in legs:
                if edge is not None:
                    most[edge] += units
                else:
                    members, ids, *_ = routes.parts[node]
                    pairs[members[0]][ids[node], ids[peer]] += units
        losing: set[_Edge] = set()
        """The heads and tails whose LSPs can lose traffic."""
        for part, among in pairs.items():
            members, _, wires, layout = routes.parts[part]
            one = routes.owner.part(len(members), layout)
            edges = [(wires[i], members[end]) for i, end in one.edges]
            units, closed, used = one.fill([most.get(e, 0) for e in edges], among)
            for edge, n in zip(edges, units.tolist(), strict=True):
                most[edge] += n
            closed |= [edge in routes.blocked for edge in edges]
            lost = (used & closed).any(axis=1).tolist()
            losing.update(
                (members[head], members[tail])
                for (head, tail), loses in zip(among, lost, strict=True)
                if loses
            )

        def loses(node: int, edge: _Edge | None, peer: int, losing=losing) -> bool:
            if edge is None:
                return (node, peer) in losing
            return edge in routes.blocked or most[edge] > routes.capacity[edge]

        if found := _ways_back(ways, place, loses):
            return indices, found[0]
    return None
