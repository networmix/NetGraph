"""Delay projections from one leaf's final placement records."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
from graphlib import CycleError, TopologicalSorter
from typing import TYPE_CHECKING, Literal, cast

import netgraph_core as ngc
import numpy as np
from netlab_model import DeliveredByPathDelay, PathDelayBin
from numpy.typing import NDArray

from ngraph.model._typed_network import DirectedLink

if TYPE_CHECKING:
    from ngraph.analysis.meshes import MeshDelivery
    from ngraph.analysis.placement_values import _Draw
    from ngraph.analysis.topology import _Topology

    # A question that reads delays has its LSPs described, never a `WholeDelivery`.
    _Described = ngc.ForwardingDelivery | ngc.PlacementResult | MeshDelivery

_ZERO = Fraction(0)
_Bins = Counter[Fraction]
_INSTALLED_DELAY_REASON = "installed forwarding replay is not covered"


@dataclass(frozen=True)
class _DelayRefusal:
    kind: Literal["ambiguous", "not-covered"]
    detail: str


@dataclass(frozen=True)
class _DelayRange:
    lower: int
    upper: int
    detail: str


_GroupReading = int | tuple[int, _DelayRange | _DelayRefusal]


class _DelayGroups:
    """Keep ordered bound groups and their memberships by parent demand."""

    def __init__(
        self,
        names: tuple[str, ...],
        bounds: tuple[tuple[int | Fraction, tuple[int, ...]], ...],
    ):
        self.count = len(bounds)
        self.memberships: dict[str, list[tuple[int, int, int | Fraction]]] = {}
        for group, (limit, positions) in enumerate(bounds):
            for position in positions:
                self.memberships.setdefault(names[position], []).append(
                    (group, position, limit)
                )


def _delay_of(topology: _Topology, column: NDArray[np.object_], ref) -> Fraction:
    if isinstance(ref, DirectedLink):
        return column[ref.link, topology._link_side(ref)]
    return _ZERO


def _entry_bins(topology: _Topology, column, draw: _Draw) -> _Bins | None:
    result = cast("_Described", draw.delivery)
    if not result.delivered:
        return Counter()
    if sum(row.delivered for row in result.by_tunnel) != result.delivered:
        return None
    if draw.mesh_program is not None:
        hops = {entry.entry_id: entry.hops for entry in draw.mesh_program.tunnels}
    else:
        program = draw.program if draw.native is None else draw.native.program
        if program is None:
            return None
        hops = {
            entry.entry_id: None
            if (edges := entry.edges) is None
            else tuple(topology.edge_refs[edge] for edge in edges)
            for entry in program.tunnels
        }
    bins: _Bins = Counter()
    for row in result.by_tunnel:
        if row.delivered:
            if (path := hops.get(row.entry_id)) is None:
                return None
            delay = sum((_delay_of(topology, column, ref) for ref in path), _ZERO)
            bins[delay] += row.delivered
    return bins


@dataclass(frozen=True)
class _Arc:
    edge: int
    end: int
    delay: Fraction
    units: int


@dataclass(frozen=True)
class _Stop:
    node: int
    classes: _Bins
    arcs: tuple[_Arc, ...]

    def explain(self, topology: _Topology) -> str:
        def name(node):
            return (
                topology.node_names[node]
                if node < len(topology.node_names)
                else f"virtual node {node}"
            )

        classes = ", ".join(
            f"{n} at delay {d}" for d, n in sorted(self.classes.items())
        )

        def link(arc):
            ref = topology.edge_refs[arc.edge]
            if isinstance(ref, DirectedLink) and topology._link_labels is not None:
                return repr(topology._link_label(ref.link))
            return str(ref)

        links = ", ".join(
            f"{link(arc)} to {name(arc.end)!r} ({arc.units} units)" for arc in self.arcs
        )
        return f"node {name(self.node)!r} holds [{classes}]; used links [{links}]"


def _spans(order, outgoing, targets) -> dict[int, tuple[Fraction, Fraction]]:
    """Least and greatest carried-path delays to delivery, excluding dead ends."""
    spans = dict.fromkeys(targets, (_ZERO, _ZERO))
    for node in reversed(order):
        paths = [
            (arc.delay + low, arc.delay + high)
            for arc in outgoing.get(node, ())
            if (span := spans.get(arc.end)) is not None
            for low, high in (span,)
        ]
        if paths:
            spans[node] = min(lo for lo, _ in paths), max(hi for _, hi in paths)
    return spans


def _walk(
    order,
    outgoing,
    targets,
    injected,
    delivered: int,
    choice: tuple[int, tuple[_Bins, _Bins]] | None = None,
) -> _Bins | _Stop | None:
    at = {node: Counter({_ZERO: units}) for node, units in injected.items()}
    bins: _Bins = Counter()
    for node in order:
        classes = at.pop(node, Counter())
        arcs = tuple(outgoing.get(node, ()))
        if node in targets:
            bins.update(classes)
            continue
        if not classes:
            if arcs:
                return None
            continue
        units_out = sum(arc.units for arc in arcs)
        units_in = sum(classes.values())
        if units_out > units_in:
            return None
        if len(classes) == 1:
            (delay,) = classes
            shares = (Counter({delay: arc.units}) for arc in arcs)
        elif (
            arcs
            and units_out == units_in
            and all(
                arc.end == arcs[0].end and arc.delay == arcs[0].delay
                for arc in arcs[1:]
            )
        ):
            # Every unit reaches the same node with the same added delay.
            arcs = arcs[:1]
            shares = (classes,)
        elif choice is not None and node == choice[0]:
            shares = iter(choice[1])
        else:
            return _Stop(node, classes, arcs)
        for arc, sent in zip(arcs, shares, strict=True):
            receiving = at.setdefault(arc.end, Counter())
            for delay, units in sent.items():
                if units:
                    receiving[delay + arc.delay] += units
    return bins if sum(bins.values()) == delivered else None


def _witness(stop: _Stop, order, outgoing, targets, injected, delivered):
    # With several sources, a walk could preserve the total but deliver the
    # wrong source's units. With one source, the leaf total certifies delivery.
    if len(injected) != 1 or len(stop.classes) != 2 or len(stop.arcs) != 2:
        return None
    (fast, n_fast), (slow, n_slow) = sorted(stop.classes.items())
    first, second = stop.arcs
    if first.units + second.units != n_fast + n_slow:
        return None
    pair = []
    for k in (min(first.units, n_fast), max(0, first.units - n_slow)):
        shares = (
            Counter({fast: k, slow: first.units - k}),
            Counter({fast: n_fast - k, slow: n_slow - first.units + k}),
        )
        bins = _walk(order, outgoing, targets, injected, delivered, (stop.node, shares))
        if not isinstance(bins, Counter):
            return None
        pair.append(bins)
    return pair if pair[0] != pair[1] else None


def _delay_steps(
    events: dict[Fraction, tuple[int, int]], budget: int
) -> list[tuple[Fraction, tuple[int, int]]]:
    """Keep monotone count increases, moving lower steps later and upper steps earlier."""
    steps = sorted(events.items())
    if len(steps) <= budget:
        return steps
    groups = budget // 2
    width = (len(steps) + groups - 1) // groups
    rounded = []
    for start in range(0, len(steps), width):
        group = steps[start : start + width]
        lower = sum(change[0] for _, change in group)
        upper = sum(change[1] for _, change in group)
        if upper:
            rounded.append((group[0][0], (0, upper)))
        if lower:
            rounded.append((group[-1][0], (lower, 0)))
    return rounded


def _within_bounds(
    order, outgoing, targets, injected, delivered: int, bound: int | Fraction
) -> tuple[int, int] | None:
    """Enclose the timely count of every assignment of units to carried paths."""
    # The per-node step budget grows with the carried graph. Each link can add
    # at most that many steps to its successor, even with exponentially many
    # distinct path delays. The budget limits storage, not which cases run.
    budget = max(2, len(order) + sum(map(len, outgoing.values())))
    totals = dict(injected)
    pending = {node: {_ZERO: (units, units)} for node, units in injected.items()}
    lower = upper = 0
    for node in order:
        events = pending.pop(node, {})
        total = totals.get(node, 0)
        if node in targets:
            for delay, (lo, hi) in events.items():
                if delay <= bound:
                    lower += lo
                    upper += hi
            continue

        exits: dict[tuple[int, Fraction], int] = {}
        for arc in outgoing.get(node, ()):
            key = arc.end, arc.delay
            exits[key] = exits.get(key, 0) + arc.units
        if sum(exits.values()) > total:
            return None
        if not exits:
            continue
        steps = _delay_steps(events, budget)
        for (end, delay), units in exits.items():
            totals[end] = totals.get(end, 0) + units
            arrivals = pending.setdefault(end, {})
            before_lo = before_hi = lo = hi = 0
            other = total - units
            for time, (added_lo, added_hi) in steps:
                lo += added_lo
                hi += added_hi
                # Other directions and losses together can take at most
                # "other" units, whatever delay classes fill their slots.
                after_lo = max(0, lo - other)
                after_hi = min(hi, units)
                if (after_lo, after_hi) != (before_lo, before_hi):
                    arrival = time + delay
                    old_lo, old_hi = arrivals.get(arrival, (0, 0))
                    arrivals[arrival] = (
                        old_lo + after_lo - before_lo,
                        old_hi + after_hi - before_hi,
                    )
                    before_lo, before_hi = after_lo, after_hi
    if sum(totals.get(node, 0) for node in targets) != delivered:
        return None
    return lower, upper


def _within(bins: _Bins, bound: int | Fraction) -> int:
    return sum(units for delay, units in bins.items() if delay <= bound)


def _answer(bins: _Bins, bound: int | Fraction | None) -> DeliveredByPathDelay | int:
    if bound is not None:
        return _within(bins, bound)
    return DeliveredByPathDelay(
        tuple(PathDelayBin(delay, units) for delay, units in sorted(bins.items()))
    )


def _project_delay(
    topology: _Topology,
    column: NDArray[np.object_],
    draw: _Draw,
    *,
    bound: int | Fraction | None = None,
) -> DeliveredByPathDelay | int | _DelayRange | _DelayRefusal:
    """Read final delivery in one leaf, with count bounds for a single limit."""
    routing = draw.demand.config.routing
    result = cast("_Described", draw.delivery)
    if (bins := _entry_bins(topology, column, draw)) is not None:
        return _answer(bins, bound)
    if not isinstance(routing, ngc.ShortestPaths):
        return _DelayRefusal(
            "not-covered",
            "forwarding does not expose path entries for all delivered units",
        )
    rows = result.by_source
    flows = result.edge_flows
    if (
        rows is None
        or flows is None
        or sum(row.delivered for row in rows) != result.delivered
    ):
        return _DelayRefusal(
            "not-covered", "final source delivery or directed link loads are missing"
        )
    if isinstance(flows, np.ndarray):
        carried = flows
        flows = ((int(edge), int(carried[edge])) for edge in np.flatnonzero(carried))
    injected = {row.source: row.admitted for row in rows if row.admitted}
    targets = set(draw.demand._native_endpoints[1])
    starts, ends = topology.graph.edge_sources(), topology.graph.edge_destinations()
    ordering: TopologicalSorter[int] = TopologicalSorter()
    for node in injected:
        ordering.add(node)
    outgoing: dict[int, list[_Arc]] = {}
    for edge, units in flows:
        if units:
            start, end = int(starts[edge]), int(ends[edge])
            if start in targets:
                return _DelayRefusal(
                    "not-covered", "a destination forwards carried units"
                )
            ordering.add(end, start)
            delay = _delay_of(topology, column, topology.edge_refs[edge])
            outgoing.setdefault(start, []).append(_Arc(edge, end, delay, units))
    try:
        order = tuple(ordering.static_order())
    except CycleError:
        return _DelayRefusal("not-covered", "carried links form a cycle")
    spans = _spans(order, outgoing, targets)
    sources = [(spans.get(row.source), row.delivered) for row in rows if row.delivered]
    if any(span is None for span, _ in sources):
        return _DelayRefusal(
            "not-covered", "a delivering source has no carried path to delivery"
        )
    reached = [(span, units) for span, units in sources if span is not None]
    if all(lo == hi for (lo, hi), _ in reached):
        bins = Counter()
        for (lo, _), units in reached:
            bins[lo] += units
        return _answer(bins, bound)

    walk = _walk(order, outgoing, targets, injected, result.delivered)
    if isinstance(walk, Counter):
        return _answer(walk, bound)
    if bound is not None and all(hi <= bound or lo > bound for (lo, hi), _ in reached):
        return sum(units for (_, hi), units in reached if hi <= bound)
    if walk is None:
        return _DelayRefusal(
            "not-covered", "carried units do not account for final delivery"
        )

    if bound is not None:
        counts = _within_bounds(
            order, outgoing, targets, injected, result.delivered, bound
        )
        if counts is None:
            return _DelayRefusal(
                "not-covered", "carried units do not account for final delivery"
            )
        lower, upper = counts
        if sum(walk.classes.values()) == sum(injected.values()) == result.delivered:
            # Every admitted unit passes this stop and is delivered. Its
            # exact arrival class there and the suffix span bound its count.
            shortest, longest = spans[walk.node]
            lower = max(lower, _within(walk.classes, bound - longest))
            upper = min(upper, _within(walk.classes, bound - shortest))
        if lower == upper:
            return lower
        return _DelayRange(lower, upper, walk.explain(topology))

    detail = walk.explain(topology)
    pair = _witness(walk, order, outgoing, targets, injected, result.delivered)
    if pair is not None:
        choices = [
            "(" + ", ".join(f"({d}, {n})" for d, n in sorted(bins.items())) + ")"
            for bins in pair
        ]
        return _DelayRefusal(
            "ambiguous", f"{detail}; {choices[0]} and {choices[1]} both fit"
        )
    return _DelayRefusal("not-covered", detail)
