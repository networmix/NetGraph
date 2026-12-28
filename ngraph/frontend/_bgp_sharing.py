"""Send whole units over settled BGP and share full links, as NetLab-Sim does.

An edge is (link, sending router) in Model rows. An entry is one of the ways on which
the traffic of a demand comes to an edge: the LSP, whether the traffic came to the
router inside it, and the links that remain. An LSP is its tail, its number and its
head, and () stands for traffic outside LSPs.
"""

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from fractions import Fraction
from typing import NamedTuple

from netlab_model import lsp_units
from netlab_sim.bgp import (
    Step,
    Walk,
    highest_averages,
    loss_groups,
    route_order,
)

_Edge = tuple[int, int]
_Entry = tuple[tuple[int, ...], bool, tuple[int, ...]]
_Group = tuple[str | None, int, int]
"""The LSPs of a mesh from a head to a tail."""

_Limits = dict[_Edge, dict[_Entry | None, int]]
"""The units of a demand that may pass a full edge, by entry. None stands for the
entries without a number of their own."""


class SharingDidNotSettle(Exception):
    """Some edges lose traffic for each other, and the rounds of the loss rule go on.

    `rounds` is None if they came to an earlier state again.
    """

    def __init__(self, edges: Collection[_Edge], rounds: int | None):
        self.edges, self.rounds = tuple(sorted(edges)), rounds


class Row(NamedTuple):
    """One demand and the choices of every router on its way, in their order."""

    source: int
    target: int
    mesh: str | None
    units: int
    order: Sequence[tuple[int, Sequence[tuple[int, int, Fraction]]]]


class Flow(NamedTuple):
    """What one demand does on fixed LSPs under some limits."""

    delivered: int
    sent: Mapping[_Edge, dict[_Entry, int]]
    passed: Mapping[_Edge, int]
    entered: Mapping[_Group, int]
    """The units that each head has for its LSPs, also if it has none."""
    tunnels: list[tuple[int, int, int]]
    """The head of each LSP, with the units sent into it and those that leave it."""


def _walk(
    routes,
    row: Row,
    installed: Mapping[_Group, Sequence[tuple[int, ...]]],
    first: Mapping[_Group, int],
    limits: _Limits,
    cuts: Collection[_Edge] = (),
    steps: dict | None = None,
) -> Flow:
    """Send one demand. `first` has the units that others sent into each group before.

    An edge in `cuts` passes its limits, whatever comes to it. `steps` gets the units
    between the states of the traffic.
    """
    source, target, mesh, amount, order = row
    incoming = defaultdict(int, {source: amount})
    sent: dict[_Edge, dict[_Entry, int]] = defaultdict(dict)
    passed: dict[_Edge, int] = defaultdict(int)
    entered: dict[_Group, int] = defaultdict(int)
    tunnels = []
    left = {edge: dict(entries) for edge, entries in limits.items()}

    def follow(here: int, lsp, path: tuple[int, ...], units: int, inside: bool) -> int:
        for i, wire in enumerate(path):
            if not units:
                return 0
            edge = wire, here
            there = routes.end[edge]
            entry = lsp, inside, path[i:]
            entries = sent[edge]
            entries[entry] = entries.get(entry, 0) + units
            if edge in routes.blocked:
                return 0
            if steps is not None:
                state = (here, lsp, path[i:]) if inside else (here,)
                after = (there, lsp, path[i + 1 :]) if path[i + 1 :] else (there,)
                steps[state, after, edge] = steps.get((state, after, edge), 0) + units
            if edge in cuts:
                return 0
            allowed = left.get(edge)
            if allowed is not None:
                key = entry if entry in allowed else None
                if key in allowed:
                    units = min(units, allowed[key])
                    allowed[key] -= units
            passed[edge] += units
            here, inside = there, True
        incoming[here] += units
        return units

    for edge in cuts:
        for entry, units in limits.get(edge, {}).items():
            assert entry is not None
            lsp, _, path = entry
            follow(routes.end[edge], lsp, path[1:], units, True)
    for node, legs in order:
        count = incoming[node]
        if not count or not legs:
            continue
        for (peer, wire, _), units in zip(
            legs, highest_averages(count, [w for _, _, w in legs]), strict=True
        ):
            if wire >= 0:
                follow(node, (), (wire,), units, False)
                continue
            group = mesh, node, peer
            entered[group] += units
            paths = installed.get(group, ())
            shares = lsp_units(first.get(group, 0), units, len(paths))
            for i, (path, share) in enumerate(zip(paths, shares, strict=True)):
                arrived = follow(node, (peer, i, node), path, share, False)
                tunnels.append((node, share, arrived))
    return Flow(incoming[target], sent, passed, entered, tunnels)


def _steps(row: Row, steps: Mapping[tuple, int]) -> Walk:
    """The way of a demand without losses, for the order of the full edges."""
    place = {node: i for i, (node, _) in enumerate(row.order)}

    def rank(state):
        """After the head of an LSP and before its tail, which both look routes up."""
        if len(state) == 1:
            return place[state[0]], 1, 0, ()
        _, (tail, number, head), path = state
        return place[tail], 0, -len(path), (number, path, state[0], head)

    ranks = {state: rank(state) for key in steps for state in key[:2]}
    return Walk(
        ((row.source,),),
        tuple(
            Step(state, after, edge, units)
            for (state, after, edge), units in sorted(
                steps.items(), key=lambda item: ranks[item[0][0]]
            )
        ),
        {state: i for i, state in enumerate(sorted(ranks, key=ranks.__getitem__))},
    )


class Sharing:
    """The demands of one priority on fixed LSPs, in the order of their leaves."""

    def __init__(self, routes, rows, indices, installed, residual):
        self.routes, self.rows, self.indices = routes, rows, indices
        self.installed, self.residual = installed, residual
        self.flows: dict[int, Flow] = {}
        self.first: dict[int, dict[_Group, int]] = {}
        """The units that the demands before each one sent into its groups."""
        self.limits: dict[int, _Limits] = {}
        self.cuts: frozenset[_Edge] = frozenset()
        self.asks: dict[int, dict[_Edge, int]] = {}
        self.reach: dict[int, frozenset[_Edge]] = {}

    def settle(self) -> dict[int, Flow]:
        self._renew({})
        full = [e for e, n in self._arrivals().items() if n > self.residual[e]]
        if full:
            # The rule for all edges at once confirms the state, or finds one.
            self._from_full_load(self._in_order(full))
        return self.flows

    def _renew(self, limits, cuts: frozenset[_Edge] = frozenset()) -> None:
        """Send the demands again whose limits or first units have changed."""
        cut = cuts | self.cuts if cuts != self.cuts else frozenset()
        first: dict[_Group, int] = {}
        for i in self.indices:
            new = limits.get(i, {})
            if (
                i not in self.flows
                or new != self.limits.get(i, {})
                or any(first.get(k, 0) != n for k, n in self.first[i].items())
                or cut
                and not cut.isdisjoint(self._reach(i))
            ):
                flow = _walk(
                    self.routes, self.rows[i], self.installed, first, new, cuts
                )
                self.flows[i] = flow
                self.first[i] = {k: first.get(k, 0) for k in flow.entered}
                self.asks.pop(i, None)
            for group, units in self.flows[i].entered.items():
                first[group] = first.get(group, 0) + units
        self.limits, self.cuts = limits, cuts

    def _reach(self, i: int) -> frozenset[_Edge]:
        """The edges that a demand can come to."""
        if i not in self.reach:
            row, edges = self.rows[i], set()
            for node, legs in row.order:
                for peer, wire, _ in legs:
                    paths = (
                        ((wire,),)
                        if wire >= 0
                        else self.installed.get((row.mesh, node, peer), ())
                    )
                    for path in paths:
                        here = node
                        for link in path:
                            edges.add((link, here))
                            here = self.routes.end[link, here]
            self.reach[i] = frozenset(edges)
        return self.reach[i]

    def _arrivals(self) -> dict[_Edge, int]:
        totals: dict[_Edge, int] = {}
        for i in self.indices:
            if i not in self.asks:
                self.asks[i] = {
                    edge: sum(entries.values())
                    for edge, entries in self.flows[i].sent.items()
                    if edge not in self.routes.blocked
                }
            for edge, units in self.asks[i].items():
                totals[edge] = totals.get(edge, 0) + units
        return totals

    def _divide(self, edge: _Edge) -> dict[int, int]:
        """The units of each leaf that pass an edge. Every pair competes by itself."""
        claims = {i: n for i in self.indices if (n := self.asks[i].get(edge))}
        passing = min(self.residual[edge], sum(claims.values()))
        shares = highest_averages(passing, list(claims.values()))
        return dict(zip(claims, shares, strict=True))

    def _split(self, i: int, edge: _Edge, passing: int) -> dict[_Entry | None, int]:
        """Divide what a demand passes among its entries on an edge."""
        entries = self.flows[i].sent[edge]
        if len(entries) < 2:
            return {None: passing}

        def key(entry):
            """By tail and number of the LSP, then by the routers ahead. The LSP of the
            router itself goes first, then those of other heads in their order."""
            lsp, inside, path = entry
            ahead = route_order(edge[1], path, lambda link, a: self.routes.end[link, a])
            return lsp[:2], ahead, inside, lsp[2:]

        ways = sorted(entries, key=key)
        shares = highest_averages(passing, [entries[way] for way in ways])
        return dict(zip(ways, shares, strict=True))

    def _reduced(self, limits, shares):
        """The limits with those of further edges, for the demands that lose there."""
        out = {i: dict(rows) for i, rows in limits.items()}
        for edge, passing in shares.items():
            for i, units in passing.items():
                if units < self.asks[i][edge]:
                    out.setdefault(i, {})[edge] = self._split(i, edge, units)
        return out

    def _in_order(self, full: Sequence[_Edge]):
        """Settle the full edges in the order of the traffic, a ring in rounds."""
        walks = []
        for i in self.indices:
            if not self.asks[i].keys().isdisjoint(full):
                steps: dict = {}
                row = self.rows[i]
                _walk(self.routes, row, self.installed, self.first[i], {}, (), steps)
                walks.append(_steps(row, steps))
        limits: dict[int, _Limits] = {}
        for edges, ring in loss_groups(full, self.residual, walks):
            if ring:
                limits = self._in_rounds(edges, limits)
            else:
                self._arrivals()
                limits = self._reduced(limits, {e: self._divide(e) for e in edges})
                self._renew(limits)
        return limits

    def _from_full_load(self, limits) -> None:
        """Repeat the loss rule on all edges at once, from all that comes to them."""
        seen: set[frozenset] = set()
        contested: set[_Edge] = set()
        most = max(64, len(self.residual) + 1)
        for _ in range(most):
            shares = {
                edge: self._divide(edge)
                for edge, units in self._arrivals().items()
                if units > self.residual[edge]
            }
            wanted = self._reduced({}, shares)
            if limits == wanted:
                return
            key = frozenset(
                (i, edge, entry, units)
                for i, rows in wanted.items()
                for edge, entries in rows.items()
                for entry, units in entries.items()
            )
            if key in seen:
                raise SharingDidNotSettle(contested, None)
            seen.add(key)
            contested |= shares.keys()
            self._renew(wanted)
            limits = wanted
        raise SharingDidNotSettle(contested, most)

    def _in_rounds(self, edges: Sequence[_Edge], limits):
        """Settle edges that lose traffic for each other.

        The first round starts from nothing carried. Each one sends all that comes to
        the ring again and shares every edge by what the last round carried.
        """
        ring = frozenset(edges)
        crossing = {
            i: ring & self._reach(i)
            for i in self.indices
            if not ring.isdisjoint(self._reach(i))
        }
        carried: dict[tuple[int, _Edge], dict[_Entry | None, int]] = {}
        past = None
        rounds = 64 * len(edges)
        for _ in range(rounds):
            wanted = dict(limits)
            for i, own in crossing.items():
                kept = {edge: carried.get((i, edge), {}) for edge in own}
                wanted[i] = {**limits.get(i, {}), **kept}
            self._renew(wanted, ring)
            self._arrivals()
            shares = {edge: self._divide(edge) for edge in edges}
            now = {}
            for edge, passing in shares.items():
                for i, units in passing.items():
                    parts = self._split(i, edge, units)
                    if None in parts:
                        (entry,) = self.flows[i].sent[edge]
                        parts = {entry: units}
                    if parts := {entry: n for entry, n in parts.items() if n}:
                        now[i, edge] = parts
            if now == carried:
                out = self._reduced(limits, shares)
                self._renew(out)
                return out
            if now == past:
                raise SharingDidNotSettle(edges, None)
            past, carried = carried, now
        raise SharingDidNotSettle(edges, rounds)
