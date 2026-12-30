"""Admission and delivery on fixed, validated table walks."""

from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from heapq import heapify, heappop, heappush
from typing import Protocol

import netgraph_core as ngc


class Visit(Protocol):
    @property
    def action(self) -> str: ...

    @property
    def arcs(self) -> tuple[tuple[int, int, int], ...]: ...

    @property
    def context(self) -> tuple[int, int]: ...


Walk = tuple[Visit, ...]


def shares(total: int, weights: Sequence[int]) -> list[int]:
    """Divide whole units by highest averages; an equal claim goes to the earlier one."""
    size = sum(weights)
    if not size:
        return [0] * len(weights)
    # Quotients at least sum(weights) / total form a prefix. At most
    # len(weights) - 1 allocations remain after taking that prefix.
    result = [total * weight // size for weight in weights]
    remaining = total - sum(result)
    if remaining:
        queue = [
            (-Fraction(weight, result[i] + 1), i)
            for i, weight in enumerate(weights)
            if weight
        ]
        heapify(queue)
        for _ in range(remaining):
            _, i = heappop(queue)
            result[i] += 1
            heappush(queue, (-Fraction(weights[i], result[i] + 1), i))
    return result


@dataclass(slots=True)
class _Traffic:
    delivered: int
    path: int
    arriving: dict[int, int]
    loads: dict[int, int]


def _trace(walk: Walk, amount: int, carried: Mapping[int, int]) -> _Traffic:
    """Split at each visit, with independently settled departures at busy links."""
    incoming = [amount, *([0] * (len(walk) - 1))]
    result = _Traffic(0, 0, {}, {})
    for units, visit in zip(incoming, walk, strict=True):
        if visit.action == "receive":
            result.delivered += units
        elif visit.action == "drop" or not visit.arcs:
            result.path += units
        elif visit.action == "hand_to":
            ((target, _, _),) = visit.arcs
            incoming[target] += units
        else:
            portions = shares(units, tuple(weight for _, _, weight in visit.arcs))
            for share, (target, wire, _) in zip(portions, visit.arcs, strict=True):
                if target < 0:
                    result.path += share
                else:
                    if share:
                        result.arriving[wire] = share
                    passed = carried.get(wire, share)
                    if passed:
                        result.loads[wire] = passed
                        incoming[target] += passed
    return result


class ConflictingContexts(ValueError):
    """A claim needs distinct forwarding visits at the same physical router."""

    def __init__(
        self,
        row: int,
        router: int,
        first: tuple[int, int],
        second: tuple[int, int],
        path: tuple[int, ...] | None,
    ):
        self.row = row
        self.router = router
        self.contexts = first, second
        self.path = path


def _revisit_path(walk, wires, routers, repeated, first):
    """Find a concrete path through both visits, if they are on one branch."""
    parents = {}
    toward = {repeated: repeated}
    for i in sorted(routers):
        for target, _, weight in walk[i].arcs:
            if target >= 0 and weight:
                parents.setdefault(target, i)
    for i in sorted(routers, reverse=True):
        if i >= repeated:
            continue
        for target, _, weight in walk[i].arcs:
            if weight and target in toward:
                toward[i] = target
                break
    before = next(
        (
            i
            for i in toward
            if i != repeated
            and routers[i] == routers[repeated]
            and walk[i].action != "hand_to"
            and walk[i].context == first
        ),
        None,
    )
    if before is None:
        return None
    prefix = [before]
    while prefix[-1] in parents:
        prefix.append(parents[prefix[-1]])
    prefix.reverse()
    while prefix[-1] != repeated:
        prefix.append(toward[prefix[-1]])
    nodes = [routers[i] for i in prefix]
    j = repeated
    while onwards := next(
        (
            (target, wire)
            for target, wire, weight in walk[j].arcs
            if target >= 0 and weight
        ),
        None,
    ):
        j, wire = onwards
        nodes.append(nodes[-1] if wire < 0 else wires[wire][1])
    return tuple(node for i, node in enumerate(nodes) if i == 0 or node != nodes[i - 1])


def _physical_edges(walk, wires, source, row):
    """Contract handoffs within one router, retaining physical branch weights."""
    routers = {0: source}
    contexts: dict[int, tuple[int, int]] = {}
    live = {}
    for i, visit in enumerate(walk):
        if i not in routers:
            continue
        router = routers[i]
        # An immediate handoff just selects the local forwarding context.
        # Distinct departures (or final deliveries/drops) must not be merged.
        if visit.action != "hand_to":
            first = contexts.setdefault(router, visit.context)
            if first != visit.context:
                path = _revisit_path(walk, wires, routers, i, first)
                raise ConflictingContexts(row, router, first, visit.context, path)
        for target, wire, weight in visit.arcs:
            if target < 0 or weight == 0:
                continue
            if visit.action == "hand_to":
                next_router = router
            else:
                start, next_router = wires[wire]
                assert router == start
                live[wire] = weight
            routers[target] = next_router
    return live


def _live_prefix(walk: Walk, amount: int, spent: Mapping[int, int]) -> int:
    """An installed dead or fully spent branch cannot take any unit of a lossless offer."""
    if _trace(walk, amount, spent).delivered == amount:
        return amount
    low, high = 0, amount
    while low + 1 < high:
        middle = (low + high) // 2
        if _trace(walk, middle, spent).delivered != middle:
            high = middle
        else:
            low = middle
    return low


def admit(
    walks: tuple[Walk, ...],
    asks: tuple[int, ...],
    residual: Mapping[int, int],
    wires: tuple[tuple[int, int], ...],
    endpoints: tuple[tuple[int, int], ...],
    node_count: int,
    quantum: float,
) -> tuple[int, ...]:
    """Place one ordered priority on its recorded hop-by-hop programs."""
    live = [
        _physical_edges(walk, wires, source, i)
        for i, (walk, (source, _)) in enumerate(zip(walks, endpoints, strict=True))
    ]
    edges = list(wires)
    capacities = [residual.get(i, 0) for i in range(len(edges))]
    spent = dict.fromkeys((wire for wire, cap in enumerate(capacities) if cap == 0), 0)
    limits = tuple(
        _live_prefix(walk, ask, spent) for walk, ask in zip(walks, asks, strict=True)
    )
    # Explicit weighted DAGs omit zero-capacity edges. A whole Path
    # entry keeps its weight at a zero-capacity edge. For a live prefix
    # of L, its DAG wins the first L turns against a weight-one Path:
    # at turn L the quotients tie and the earlier DAG still wins.
    terminal = node_count
    blocked_by_source = {}
    for limit, ask, (source, _) in zip(limits, asks, endpoints, strict=True):
        if 0 < limit < ask and source not in blocked_by_source:
            blocked_by_source[source] = len(edges)
            edges.append((source, terminal))
            capacities.append(0)
    node_count += bool(blocked_by_source)
    if not edges:
        return (0,) * len(asks)
    start, end = zip(*edges, strict=True)
    graph = ngc.Graph(node_count, start, end, capacities, [1] * len(edges), quantum)
    ids = {int(wire): edge for edge, wire in enumerate(graph.input_positions())}
    claims = {}
    for rank, (ask, limit, (source, target), branches) in enumerate(
        zip(asks, limits, endpoints, live, strict=True)
    ):
        parents = [[] for _ in range(node_count)]
        weights = [0] * len(edges)
        if limit:
            for wire, weight in branches.items():
                a, b = wires[wire]
                parents[b].append((ids[wire], a))
                weights[ids[wire]] = weight
        offsets = [0]
        ranked_edges, ranked_parents = [], []
        for items in parents:
            for edge, parent in sorted(items):
                ranked_edges.append(edge)
                ranked_parents.append(parent)
            offsets.append(len(ranked_edges))
        dag = ngc.PredecessorDAG.from_csr(graph, offsets, ranked_parents, ranked_edges)
        destinations = (target,)
        if 0 < limit < ask:
            destinations = (target, terminal)
            drain = ngc.Path(graph, ((ids[blocked_by_source[source]],),))
            program = ngc.ForwardingProgram.from_routes(
                graph,
                source,
                destinations,
                (
                    ngc.RouteDefinition(source, dag, weight=limit),
                    ngc.RouteDefinition(source, drain),
                ),
                allocation=ngc.RouteAllocation.WEIGHTED,
                weight_basis=ngc.WeightBasis.EXPLICIT,
                edge_weights=weights,
            )
        else:
            program = ngc.ForwardingProgram.from_dag(
                graph,
                source,
                destinations,
                dag,
                allocation=ngc.RouteAllocation.WEIGHTED,
                weight_basis=ngc.WeightBasis.EXPLICIT,
                edge_weights=weights,
            )
        claims[rank] = ngc.Claim(source, destinations, ask, ngc.Pinned(program))
    placed = ngc.place_priority(graph, claims)
    return tuple(int(row.admitted) for row in placed.rows.values())


class SharingFailure(ValueError):
    """A sharing component that did not produce a valid delivery."""

    def __init__(self, reason: str, rows, wires):
        super().__init__(reason)
        self.rows = tuple(sorted(rows))
        self.wires = tuple(sorted(wires))


def _components(deps: dict[int, set[int]]) -> Iterator[list[int]]:
    """Strongly connected groups in dependency order, without recursion."""
    successors: dict[int, list[int]] = {edge: [] for edge in deps}
    for edge, parents in deps.items():
        for parent in parents:
            successors[parent].append(edge)
    order = []
    seen = set()
    for edge in deps:
        if edge in seen:
            continue
        seen.add(edge)
        stack = [(edge, iter(successors[edge]))]
        while stack:
            head, children = stack[-1]
            child = next(children, None)
            if child is None:
                order.append(head)
                stack.pop()
            elif child not in seen:
                seen.add(child)
                stack.append((child, iter(successors[child])))
    seen.clear()
    for head in reversed(order):
        if head in seen:
            continue
        group = [head]
        seen.add(head)
        for edge in group:
            for parent in deps[edge] - seen:
                group.append(parent)
                seen.add(parent)
        yield group


def deliver(
    walks: tuple[Walk, ...], injections: tuple[int, ...], residual: dict[int, int]
) -> tuple[_Traffic, ...]:
    """Share link capacity among a priority's actual arrivals in address order."""
    sends = tuple(_trace(w, a, {}) for w, a in zip(walks, injections, strict=True))
    arrivals: dict[int, list[int]] = defaultdict(list)
    totals: dict[int, int] = defaultdict(int)
    for i, send in enumerate(sends):
        for wire, amount in send.arriving.items():
            totals[wire] += amount
            arrivals[wire].append(i)
    busy = {
        wire: rows for wire, rows in arrivals.items() if totals[wire] > residual[wire]
    }
    if busy:
        deps: dict[int, set[int]] = {wire: set() for wire in busy}
        carried: list[dict[int, int]] = [{} for _ in walks]
        for i, (walk, sent) in enumerate(zip(walks, sends, strict=True)):
            before: list[set[int]] = [set() for _ in walk]
            for at, visit in enumerate(walk):
                for target, wire, _ in visit.arcs:
                    if target < 0:
                        continue
                    if wire < 0:
                        before[target].update(before[at])
                    elif wire in sent.arriving:
                        if wire in busy:
                            carried[i][wire] = 0
                            deps[wire].update(before[at])
                            before[target].add(wire)
                        else:
                            before[target].update(before[at])

        def settle(wire: int, inputs: dict[int, _Traffic]) -> tuple[int, ...]:
            weights = tuple(inputs[i].arriving.get(wire, 0) for i in busy[wire])
            return tuple(shares(min(residual[wire], sum(weights)), weights))

        components = tuple(_components(deps))
        for component in components:
            # An individual table walk is acyclic. A joint dependency cycle
            # can still exist if different walks meet links in different orders.
            rows = {i for wire in component for i in busy[wire]}
            previous = tuple(tuple(0 for _ in busy[wire]) for wire in component)
            before_previous = None
            kept = previous
            for turn in range(1, 64 * len(component) + 1):
                inputs = {i: _trace(walks[i], injections[i], carried[i]) for i in rows}
                current = tuple(settle(wire, inputs) for wire in component)
                for wire, values in zip(component, current, strict=True):
                    for i, amount in zip(busy[wire], values, strict=True):
                        carried[i][wire] = amount
                if (len(component) == 1 and component[0] not in deps[component[0]]) or (
                    current == previous
                ):
                    break
                if current == before_previous:
                    raise SharingFailure(
                        "does not settle (period two)", rows, component
                    )
                # A round depends on the state before it alone. If an earlier state
                # comes back, the rounds repeat themselves. One state is kept, and it
                # is renewed at every power of two.
                if current == kept or turn == 64 * len(component):
                    raise SharingFailure(
                        "does not settle (round limit)", rows, component
                    )
                if turn & (turn - 1) == 0:
                    kept = current
                before_previous, previous = previous, current
        sends = tuple(
            _trace(w, a, c) for w, a, c in zip(walks, injections, carried, strict=True)
        )
        indexed = dict(enumerate(sends))
        for component in components:
            if any(
                tuple(carried[i][wire] for i in busy[wire]) != settle(wire, indexed)
                for wire in component
            ):
                rows = {i for wire in component for i in busy[wire]}
                raise SharingFailure("did not conserve arrivals", rows, component)

    for sent in sends:
        for wire, amount in sent.loads.items():
            residual[wire] -= amount
    return sends
