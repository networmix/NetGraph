"""Replay the model's recorded-table plan and publish its engine delivery."""

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import replace
from fractions import Fraction
from itertools import groupby
from types import MappingProxyType

import numpy as np
from netlab_model import (
    BoundTable,
    CaseOutputs,
    CaseRows,
    Fullest,
    InstalledBefore,
    Place,
    ReferenceColumn,
    Refusal,
    Refused,
    ReplayAmounts,
    Request,
    Result,
    ResultStudy,
    State,
    TableReplay,
    TableWalks,
    ValueColumn,
    address_order,
    case_capacities,
)
from numpy.typing import NDArray

from ngraph._errors import _PlacementDelayRefusal, _SubQuantumCapacityError
from ngraph.analysis._table_replay import (
    ConflictingContexts,
    SharingFailure,
    admit,
    deliver,
)
from ngraph.analysis.units import _capacity_units
from ngraph.frontend._capacity_refusal import reduced_capacity_refusal
from ngraph.frontend._placement_reader import _unsupported_delay
from ngraph.model._typed_network import _read_only
from ngraph.results import UnitsReport

_QUANTITIES = (
    "offered",
    "admitted",
    "delivered",
    "unadmitted",
    "dropped",
    "excused",
    "lost_capacity",
    "lost_path",
)


def forwarding_place(request: Request, key: str) -> Place:
    """Locate a question's ``forwarding.<key>``, or where it would be written."""
    questions = request.model.questions
    row = int(questions.rows((request.question,))[0])
    column = questions.column("forwarding")
    assert isinstance(column, ValueColumn)
    if column.entries is not None:
        indices, entries = column.entries
        code = int(indices[row])
        if code >= 0:
            value = entries[code].value
            if isinstance(value, dict) and key in value:
                return value[key].place
    place = request.model.place(int(column.place[row]))
    return replace(place, key_path=(*place.key_path, key))


def _places(request: Request, item: TableReplay) -> tuple[Place, Place]:
    # Name the field that selects the table, then the capture it replays.
    key = "from" if isinstance(request.forwarding, InstalledBefore) else "table"
    return forwarding_place(request, key), item.table.capture_place()


def _reduced_units(
    request: Request,
    case: CaseRows,
    report: UnitsReport,
    causes: Sequence[tuple[str, str]],
    capture: BoundTable | None,
) -> dict[int, int]:
    # Validate the case's capacity inputs even if this table sends nothing
    # across a reduced direction.
    rows = request.network.link_rows
    units = {}
    for row, amount in case_capacities(
        request.model, request.network, case.circuits
    ).items():
        index = bisect_left(rows, row)
        directions = amount if isinstance(amount, tuple) else (amount, amount)
        for side, capacity in enumerate(directions):
            try:
                units[2 * index + side] = _capacity_units(
                    capacity, report.q, ("network", "link_capacity", index, side)
                )
            except _SubQuantumCapacityError as error:
                raise reduced_capacity_refusal(
                    request,
                    error,
                    index,
                    side,
                    case.circuits,
                    causes,
                    capture,
                    range_limited=report.limited_by == "range",
                ) from error
    return units


def _direction_capacities(
    request: Request,
    directions: Iterable[int],
    q: Fraction,
    reduced: dict[int, int],
) -> Iterator[tuple[int, int]]:
    columns = request.network.capacity.from_a, request.network.capacity.from_b
    for wire in directions:
        if wire in reduced:
            yield wire, reduced[wire]
        else:
            index, side = divmod(wire, 2)
            yield (
                wire,
                _capacity_units(
                    columns[side].value_at(index),
                    q,
                    ("network", "link_capacity", index, side),
                ),
            )


def _fullest(
    request: Request,
    capacities: dict[int, int],
    residual: dict[int, int],
    *,
    case: CaseRows,
    state: int,
    q: Fraction,
    reduced: dict[int, int],
) -> Fullest | None:
    network = request.network
    model = request.model
    senders = network.a, network.b

    def edge(direction: int) -> tuple[int, int]:
        index, side = divmod(direction, 2)
        return int(network.link_rows[index]), int(senders[side][index])

    def address(item: Fullest):
        wire, sender = item.edge
        return (
            address_order(model.links.addresses[wire]),
            address_order(model.nodes.addresses[sender]),
        )

    loaded = (
        Fullest(edge(wire), capacity - residual[wire], capacity)
        for wire, capacity in capacities.items()
        if capacity > residual[wire]
    )
    winner = min(
        loaded,
        key=lambda item: (-Fraction(item.load, item.capacity), address(item)),
        default=None,
    )
    if winner is not None:
        return winner

    # All surviving directions tie at zero, including those outside the walks.
    hard = request.states[state].exclude
    nodes = set(case.nodes).union(case.drop_nodes, hard.nodes)
    links = set(case.links).union(case.drop_links, hard.links)
    edges = set(case.edges).union(case.drop_edges, hard.edges)

    def available(wires) -> Iterator[int]:
        for index, wire, a, b in wires:
            if wire in links or a in nodes or b in nodes:
                continue
            for side, sender in enumerate((a, b)):
                if (wire, sender) not in edges:
                    yield 2 * index + side

    member = model.links.column("member")
    assert isinstance(member, ReferenceColumn)
    members = member.targets
    physical = zip(
        range(len(network.link_rows)), network.link_rows, *senders, strict=True
    )
    # Model orders wires by member address and then by canonical endpoints.
    # For one sender, wire order is receiver address order.
    for _, wires in groupby(physical, key=lambda row: members[row[1]]):
        unloaded = (
            Fullest(edge(wire), 0, capacity)
            for wire, capacity in _direction_capacities(
                request, available(wires), q, reduced
            )
            if capacity > 0
        )
        winner = min(unloaded, key=lambda item: item.edge[1], default=None)
        if winner is not None:
            return winner
    return None


def _counts(
    values: tuple[tuple[int, ...], ...],
) -> NDArray[np.int64] | NDArray[np.object_]:
    if all(max(row, default=0) < 1 << 63 for row in values):
        return _read_only(np.asarray(values, dtype=np.int64))
    result = np.asarray(values, dtype=np.object_)
    result.setflags(write=False)
    return result.view()


def _whole_amount(value: Fraction) -> int | Fraction:
    return value.numerator if value.denominator == 1 else value


def _scope_keys(request: Request):
    keys = []
    for forwarding in request.forwarding_models:
        assert forwarding.domain is not None
        name = request.model.domains.addresses[forwarding.domain]
        keys.append(
            ("domain", name)
            if forwarding.mesh is None
            else ("mesh", f"{name}/{forwarding.mesh}")
        )
    return tuple(keys)


def replay(
    request: Request, report: UnitsReport, *, delay_distribution: bool = False
) -> Result[ResultStudy]:
    """Admit once per capture, then share capacity on each target case."""
    q = report.q
    delay_reason = "recorded-table replay does not expose final path attribution"
    if delay_distribution and request.leaves:
        leaf = request.leaves[0]
        name = request.model.demands.addresses[int(request.demands.rows[leaf.demand])]
        raise _PlacementDelayRefusal(0, name, "not-covered", delay_reason, study=0)
    delay_within = _unsupported_delay(request, delay_reason)
    pairs = request.pairs
    declared = pairs.demand_units(q)
    asks = tuple(map(int, pairs.split(declared)))
    discarded = tuple(
        total if reason else 0
        for total, reason in zip(declared, pairs.reasons, strict=True)
    )
    nodes = request.model.nodes.addresses
    roster = tuple(
        (
            tuple(nodes[i] for i in leaf.source),
            tuple(nodes[i] for i in leaf.destination),
        )
        for leaf in request.leaves
    )
    indices = {int(row): i for i, row in enumerate(request.demands.rows)}
    demands = tuple(indices[int(row)] for row in pairs.demand)
    column = request.demands.priority
    priorities = tuple(
        int(column.value_at(i)) if column.state[i] != State.ABSENT else 0
        for i in range(len(indices))
    )
    names = request.model.demands.addresses
    order = sorted(
        range(len(asks)),
        key=lambda i: (
            priorities[demands[i]],
            address_order(names[int(pairs.demand[i])]),
            pairs.expansion[i],
        ),
    )
    groups = tuple(
        tuple(rows) for _, rows in groupby(order, key=lambda i: priorities[demands[i]])
    )
    injected: dict[str, tuple[int, ...]] = {}
    network = request.network
    link_count = len(network.link_rows)
    device_order = sorted(range(len(nodes)), key=lambda i: address_order(nodes[i]))
    device_rank = {node: i for i, node in enumerate(device_order)}
    wires = tuple(
        direction
        for a, b in zip(network.a, network.b, strict=True)
        for direction in (
            (device_rank[int(a)], device_rank[int(b)]),
            (device_rank[int(b)], device_rank[int(a)]),
        )
    )
    scope_count = len(request.forwarding_models)

    def group_rows(plan: TableWalks, group: tuple[int, ...]):
        return tuple((i, walk) for i in group if (walk := plan.walks[i]) is not None)

    def priority_of(i: int) -> int:
        return priorities[demands[i]]

    def share(item: TableReplay, ids, walks, amounts, residual):
        try:
            return deliver(walks, amounts, residual)
        except SharingFailure as error:
            table = item.table.name
            priority = f"priority {priority_of(ids[0])}"
            rows = tuple(
                f"{names[int(pairs.demand[ids[i]])]}[{pairs.expansion[ids[i]]}]"
                for i in error.rows
            )
            network = request.network
            links = []
            for slot in error.wires:
                i, side = divmod(slot, 2)
                wire = request.model.links.identity(int(network.link_rows[i]))
                sender = nodes[int((network.a, network.b)[side][i])]
                links.append(f"{wire} from {sender}")
            raise Refused(
                (
                    Refusal(
                        "engine-refused",
                        f"Table {table}, {priority}: link sharing {error} for rows "
                        f"{', '.join(rows)} on {', '.join(links)}",
                        _places(request, item),
                        (table, priority, *rows, *links),
                    ),
                )
            ) from error

    def inject(item) -> tuple[int, ...]:
        offers = item.offers
        if offers is not None:
            if offers.q != q:
                raise Refused(
                    (
                        Refusal(
                            "range",
                            f"Capture quantum {offers.q} differs from replay quantum {q}",
                            (offers.place,),
                        ),
                    )
                )
            _reduced_units(request, item.table.capture.down, report, (), item.table)
            return offers.units
        plan = item.capture
        assert plan is not None
        reduced = _reduced_units(request, plan.case, report, (), item.table)
        residual = dict(
            _direction_capacities(request, plan.live_directions, q, reduced)
        )
        result = [0] * len(asks)
        for group in groups:
            entries = group_rows(plan, group)
            if not entries:
                continue
            ids, walks = zip(*entries, strict=True)
            amounts = tuple(asks[i] for i in ids)
            if plan.admission[demands[ids[0]]] == "controlled":
                ends = tuple(
                    (
                        device_rank[int(pairs.source[i])],
                        device_rank[int(pairs.target[i])],
                    )
                    for i in ids
                )
                try:
                    amounts = admit(
                        walks, amounts, residual, wires, ends, len(nodes), float(q)
                    )
                except ConflictingContexts as error:
                    i = ids[error.row]
                    demand = f"{names[int(pairs.demand[i])]}[{pairs.expansion[i]}]"
                    node = nodes[device_order[error.router]]
                    contexts = " and ".join(
                        f"(domain {request.model.domains.addresses[domain]!r}, destination {nodes[tail]!r})"
                        for domain, tail in error.contexts
                    )
                    if error.path is not None:
                        walk = " → ".join(
                            nodes[device_order[router]] for router in error.path
                        )
                        domains = tuple(
                            request.model.domains.addresses[domain]
                            for domain, _ in error.contexts
                        )
                        where = (
                            " and ".join(domains)
                            if domains[0] != domains[1]
                            else contexts
                        )
                        explanation = (
                            f"Walk {demand} follows {walk} and revisits {node} in {where}. "
                            "Whole-unit admission requires each physical direction's budget once per path. "
                        )
                    else:
                        explanation = (
                            f"Table {item.table.name}, walk {demand} uses physical router {node!r} in two contexts: {contexts}. "
                            "Merging these visits can change the admitted traffic. "
                        )
                    raise Refused(
                        (
                            Refusal(
                                "not-implemented",
                                explanation + "Use admission: none or recorded offers.",
                                _places(request, item),
                                (item.table.name, demand, node),
                            ),
                        )
                    ) from error
            share(item, ids, walks, amounts, residual)
            for i, amount in zip(ids, amounts, strict=True):
                result[i] = amount
        return tuple(result)

    def evaluate(item, causes, state):
        if item.table.name not in injected:
            injected[item.table.name] = inject(item)
        injection = injected[item.table.name]
        plan = item.target
        reduced = _reduced_units(request, plan.case, report, causes, None)
        capacities = dict(
            _direction_capacities(request, plan.live_directions, q, reduced)
        )
        residual = capacities.copy()
        amounts = {key: [0] * len(asks) for key in _QUANTITIES}
        totals = {key: [0] * len(indices) for key in _QUANTITIES}
        scope_loads: tuple[dict[int, int], ...] = tuple(
            defaultdict(int) for _ in range(scope_count)
        )
        recorded = item.offers is not None
        offered = injection if recorded else asks
        for i, walk in enumerate(plan.walks):
            if walk is None:
                amounts["excused"][i] = offered[i]
        for group in groups:
            entries = group_rows(plan, group)
            if not entries:
                continue
            ids, walks = zip(*entries, strict=True)
            sent = tuple(injection[i] for i in ids)
            received = share(item, ids, walks, sent, residual)
            for i, amount, traffic in zip(ids, sent, received, strict=True):
                dropped = amount - traffic.delivered
                quantities = (
                    offered[i],
                    amount,
                    traffic.delivered,
                    offered[i] - amount,
                    dropped,
                    0,
                    dropped - traffic.path,
                    traffic.path,
                )
                for key, value in zip(_QUANTITIES, quantities, strict=True):
                    amounts[key][i] = value
                scope = scope_loads[request.demands.forwarding[demands[i]]]
                for wire, units in traffic.loads.items():
                    scope[wire] += units
        for key, values in amounts.items():
            for d, value in zip(demands, values, strict=True):
                totals[key][d] += value
        left, right = [
            tuple(
                capacities.get(2 * i + side, 0) - residual.get(2 * i + side, 0)
                for i in range(link_count)
            )
            for side in range(2)
        ]
        fullest = (
            _fullest(
                request,
                capacities,
                residual,
                case=plan.case,
                state=state,
                q=q,
                reduced=reduced,
            )
            if request.max_utilization is not None
            else None
        )
        admission = ("none",) * len(indices) if recorded else plan.admission
        return (
            ReplayAmounts(
                MappingProxyType({k: tuple(v) for k, v in totals.items()}), admission
            ),
            {
                name: tuple(counts[i] for i in pairs.leaf_order)
                for name, counts in amounts.items()
            },
            left,
            right,
            fullest,
            scope_loads,
        )

    def study_result(study, cases):
        computed = []
        for item, causes in zip(cases, study.cases.causes, strict=True):
            # A counted results declaration states several tables; name the one replayed.
            with item.table.selected():
                computed.append(evaluate(item, causes, study.state))

        def amount(name: str):
            return _counts(tuple(value[0].demand[name] for value in computed))

        def scope_amount(side: int):
            return _counts(
                tuple(
                    tuple(scope.get(side + 2 * link, 0) for link in range(link_count))
                    for case in computed
                    for scope in case[5]
                )
            ).reshape((len(cases), scope_count, link_count))

        return ResultStudy(
            study.name,
            ("ok",) * len(cases),
            amount("offered"),
            amount("delivered"),
            amount("lost_capacity"),
            amount("lost_path"),
            amount("excused"),
            _counts(tuple(value[2] for value in computed)),
            _counts(tuple(value[3] for value in computed)),
            tuple(_whole_amount(total * q) for total in declared),
            tuple(
                _whole_amount((total - drop) * q)
                for total, drop in zip(declared, discarded, strict=True)
            ),
            tuple(_whole_amount(drop * q) for drop in discarded),
            pairs.reasons,
            pairs=roster,
            kind=study.kind,
            state=study.state,
            delay_within=(delay_within,) * len(cases)
            if delay_within is not None
            else None,
            case_outputs=CaseOutputs(
                len(cases), delay_distribution={i: () for i in range(len(cases))}
            )
            if delay_distribution
            else None,
            fullest=tuple(value[4] for value in computed)
            if request.max_utilization is not None
            else None,
            replay=tuple(value[0] for value in computed),
            tables=tuple(item.table for item in cases),
            scope_from_a=scope_amount(0),
            scope_from_b=scope_amount(1),
            load_scopes=_scope_keys(request),
            leaves=request.leaves,
            leaf_amounts={
                name: _counts(tuple(value[1][name] for value in computed))
                for name in _QUANTITIES
            },
        )

    return Result(
        request.token,
        q,
        tuple(
            study_result(study, cases)
            for study, cases in zip(request.studies, request.replays, strict=True)
        ),
    )
