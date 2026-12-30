"""Find the greatest tested feasible demand scale on each case."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from fractions import Fraction
from math import ceil
from typing import TYPE_CHECKING, cast

from netlab_model import ForwardingFailure, PlacementTotals

from ngraph._errors import (
    InputError,
    UnitRangeError,
    _CapacitySumRangeError,
    _PlacementCostRefusal,
    _PlacementDelayRefusal,
    core_batch_case,
)
from ngraph.analysis.cases import (
    Case,
    _ResolvedCase,
    check_case_sequence,
    resolve_cases,
)
from ngraph.analysis.demands import query_roster, roster_reference
from ngraph.analysis.flow_results import Outputs, PlacementAnalysis
from ngraph.analysis.next_hops import check_next_hops, roster_flows
from ngraph.analysis.placement import (
    Forwarding,
    PlacementQuery,
    _case_workers,
    _check_delay_column,
    _excused_leaves,
    _place,
    _placement_cases,
    _placement_workers,
    _ScaleRosters,
)
from ngraph.analysis.placement_batch import ecmp_scale_hint
from ngraph.analysis.workers import checked_workers, resolve_workers, schedule_cases
from ngraph.model.demand import PinnedDAG, PinnedRoutes, ShortestPaths
from ngraph.results import (
    ExpansionLeaf,
    MaxScaleAnalysis,
    MaxScaleProbe,
    RangeRefusal,
    Roster,
    _ScaleOutcome,
    _ScaleStop,
)
from ngraph.utils.values import Number, as_fraction

if TYPE_CHECKING:
    from ngraph.analysis.preparation import Prepared
    from ngraph.analysis.topology import _Topology


@dataclass(frozen=True)
class MaxScaleQuery:
    """Search how far every demand in a named roster can be scaled together."""

    demands: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "demands", roster_reference(self.demands, ("demands",))
        )


def _run_searches(
    query,
    prepared,
    cases,
    resolution,
    up_to,
    outputs,
    workers,
    *,
    deliveries=(),
    down_nodes=None,
    case_label: Callable[[int], str] | None = None,
):
    check_case_sequence(cases)
    roster = query_roster(prepared, query.demands)
    _check_delay_column(prepared, outputs.delay_distribution)
    # Check every case on the fixed capacity floor before probing. Only the
    # extra ingress capacity from a probe's rounded offer waits for that probe.
    for parent in roster._expansion_template:
        if parent.policy.traffic_matrix == "forecast":
            raise InputError(
                (
                    "demands",
                    query.demands,
                    parent.declaration_ordinal,
                    "forwarding",
                    "traffic_matrix",
                ),
                "a scale search computes the paths for each demand it tries",
                "forecast",
            )
    topology = roster._topology
    assert topology is not None
    jobs = _placement_cases(topology, cases, roster, use_ingress_offers=False)
    if not jobs:
        return ()
    check_next_hops(topology, jobs, roster_flows(roster))
    workers = _placement_workers(
        prepared, roster, resolve_workers(checked_workers(workers))
    )
    search_rosters = _ScaleRosters(prepared, roster)
    step = Fraction(resolution)
    last = None if up_to is None else int(Fraction(up_to) / step)
    healthy_cuts = _capacity_cuts(topology, roster)
    fixed_routes = all(_fixed_routing(row.forwarding.routing) for row in roster.leaves)

    def solve(job):
        position, (case, delivery, down) = job
        excused = _excused_leaves(roster.leaves, frozenset(down))
        live = {
            row.id
            for row, masked in zip(roster._demands, excused, strict=True)
            if not masked
        }
        cut_case = (
            case
            if delivery is None
            else resolve_cases(topology, (delivery,), replay=True)[0]
        )
        limits, shared_cuts = (
            _capacity_cuts(topology, roster, cut_case)
            if cut_case.nodes or cut_case.edges or cut_case.changes
            else healthy_cuts
        )
        physical = _capacity_limit(roster, prepared.q, step, limits, shared_cuts, live)
        # A controlled claim to or from failed endpoints consumes no
        # service. An excused lossy claim could still carry traffic on a
        # prefix of its route, so its resource use is not judged the same way.
        monotone = (
            delivery is None
            and fixed_routes
            and all(
                not masked or row.forwarding.admission == "controlled"
                for row, masked in zip(roster.leaves, excused, strict=True)
            )
        )
        try:
            return _search(
                prepared,
                query.demands,
                case.record.pattern,
                step,
                last,
                physical,
                outputs,
                excused,
                job=case,
                delivery=delivery,
                monotone=monotone,
                search_rosters=search_rosters,
            )
        except _PlacementCostRefusal as error:
            raise error.located(offset=position) from error
        except _PlacementDelayRefusal as error:
            raise error.located(offset=position) from error
        except InputError as error:
            error._case_position = (None, position)
            raise
        except (ValueError, RuntimeError) as error:
            if (failure := core_batch_case(error)) is not None:
                # Each native trial contains only this search's case.
                _, detail = failure
                where = (
                    f"case {position}" if case_label is None else case_label(position)
                )
                error.args = (f"{where}: {detail}",)
            raise

    if down_nodes is None:
        down_nodes = tuple(job.record.pattern.nodes for job in jobs)
    paired = tuple(
        enumerate(zip(jobs, deliveries or (None,) * len(jobs), down_nodes, strict=True))
    )
    with _case_workers(workers, len(jobs)) as executor:
        return schedule_cases(paired, solve, workers, executor=executor)


def _fixed_routing(routing) -> bool:
    # Equal splits and fixed-weight D'Hondt splits give each exit a
    # prefix of the same sequence of turns as the offer grows. For a
    # fixed DAG this makes full-offer loads nondecreasing on every arc.
    # Capacity and declared residual snapshots are fixed within a case.
    return isinstance(routing, (PinnedDAG, PinnedRoutes)) or (
        isinstance(routing, ShortestPaths)
        and routing.allocation != "optimized"
        and routing.tie_break in ("fewer_hops", "higher_capacity")
    )


def _capacity_cuts(
    topology: _Topology, roster: Roster, case: _ResolvedCase | None = None
):
    """Physical cuts for each leaf and shared end on the delivery network."""
    graph = topology.graph
    sources, targets = graph.edge_sources(), graph.edge_destinations()
    edge_capacities = graph.edge_capacity_units()
    excluded_nodes = set(case.nodes) if case is not None else set()
    excluded_edges = set(case.edges) if case is not None else set()
    changes = dict(case.changes) if case is not None else {}
    outgoing = defaultdict(list)
    incoming = defaultdict(list)
    # Pool attachments do not carry traffic across physical cuts.
    for edge in topology.link_edges.ravel().tolist():
        source, target = int(sources[edge]), int(targets[edge])
        if (
            edge in excluded_edges
            or source in excluded_nodes
            or target in excluded_nodes
        ):
            continue
        capacity = changes.get(edge, int(edge_capacities[edge]))
        src, dst = topology.node_names[source], topology.node_names[target]
        outgoing[src].append((dst, capacity))
        incoming[dst].append((src, capacity))

    groups = defaultdict(list)
    limits = {}
    capacities = {}
    for row in roster._demands:
        cuts = []
        for is_source, ends, arcs in (
            (True, row.endpoints.sources, outgoing),
            (False, row.endpoints.destinations, incoming),
        ):
            members = frozenset(ends)
            key = is_source, members
            if key not in capacities:
                capacities[key] = sum(
                    capacity
                    for node in members
                    for other, capacity in arcs[node]
                    if other not in members
                )
            cuts.append(capacities[key])
            groups[key].append(row.id)
        limits[row.id] = min(cuts)
    return limits, tuple(
        (capacities[key], tuple(leaves))
        for key, leaves in groups.items()
        if len(leaves) > 1
    )


def _capacity_limit(roster, q, step, limits, shared_cuts, live):
    """Last grid index not already excluded by a necessary capacity bound."""
    offers: dict[str, tuple[Fraction, int]] = {}

    def max_offer(node, rate, divisor):
        if isinstance(node, ExpansionLeaf):
            if node.id in live:
                offers[node.id] = rate, divisor
                return limits[node.id]
            return None
        # Child i first exceeds b when the parent carries k * b + i + 1.
        k = len(node.children)
        return min(
            (
                k * bound + i
                for i, child in enumerate(node.children)
                if (bound := max_offer(child, rate, divisor * k)) is not None
            ),
            default=None,
        )

    upper = min(
        (
            bound // rate
            for parent in roster._expansion_template
            if (rate := as_fraction(parent.physical_volume) * step / q) > 0
            and (bound := max_offer(parent.root, rate, 1)) is not None
        ),
        default=None,
    )
    if upper is None:
        return None

    def fits(index, terms, capacity):
        # A leaf gets at least floor(root offer / product of split sizes).
        return sum(ceil(rate * index) // divisor for rate, divisor in terms) <= capacity

    for capacity, leaves in shared_cuts:
        terms = tuple(offers[leaf] for leaf in leaves if leaf in offers)
        if len(terms) < 2 or fits(upper, terms, capacity):
            continue
        low, high = 0, upper
        while high - low > 1:
            middle = (low + high) // 2
            if fits(middle, terms, capacity):
                low = middle
            else:
                high = middle
        upper = low
    return upper


_MAX_PROBES = 1024


def _totals(
    placed: PlacementAnalysis, case: int, excused: tuple[bool, ...]
) -> PlacementTotals:
    reference = delivered = unadmitted = source_drops = edge_drops = 0
    feasible = True
    for masked, goal, ask, admit, sent, source, edge in zip(
        excused,
        placed._offered[case].tolist(),
        placed.requested[case].tolist(),
        placed.admitted[case].tolist(),
        placed.delivered[case].tolist(),
        placed.source_drops[case].tolist(),
        placed.edge_drops[case].tolist(),
        strict=True,
    ):
        if masked:
            continue
        reference += goal
        delivered += sent
        unadmitted += ask - admit
        source_drops += source
        edge_drops += edge
        feasible = feasible and sent == goal and ask == admit and source == edge == 0
    return PlacementTotals(
        reference,
        delivered,
        unadmitted,
        source_drops,
        edge_drops,
        reference - delivered,
        Fraction(delivered, reference) if reference else Fraction(1),
        feasible,
    )


def _search(
    prepared: Prepared,
    demands: str,
    case: Case,
    step: Fraction,
    last: int | None,
    physical: int | None,
    outputs: Outputs,
    excused: tuple[bool, ...],
    *,
    job: _ResolvedCase,
    delivery: Case | None,
    monotone: bool,
    search_rosters: _ScaleRosters,
) -> MaxScaleAnalysis:
    # Loads come with each trial, so that they need no other placement.
    probed = Outputs(loads=outputs.loads)
    history: list[MaxScaleProbe] = []
    by_index: dict[int, MaxScaleProbe] = {}
    best: PlacementAnalysis | None = None

    def place(scale: Fraction, selected: Outputs) -> tuple[PlacementAnalysis, bool]:
        source = (
            selected
            if delivery is None
            else replace(selected, forwarding=True, delay_distribution=False)
        )
        placed = _place(
            prepared,
            PlacementQuery(demands, scale),
            (case,),
            source,
            1,
            locate_scale=False,
            search_rosters=search_rosters,
            check_weights=False,
        )
        if delivery is None:
            return placed, False
        if placed.failed[0]:
            return placed, True
        installation = placed.outputs.forwarding
        assert installation is not None and isinstance(installation[0], Forwarding)
        delivered = (
            selected if not selected.forwarding else replace(selected, forwarding=False)
        )
        placed = cast(
            PlacementAnalysis,
            installation[0]._run(cases=(delivery,), outputs=delivered, workers=1),
        )
        if selected.forwarding:
            placed = replace(
                placed, outputs=replace(placed.outputs, forwarding=installation)
            )
        return placed, False

    def record(index: int, trial: MaxScaleProbe) -> _ScaleOutcome:
        by_index[index] = trial
        history.append(trial)
        return trial.outcome

    def probe(index: int) -> _ScaleOutcome:
        nonlocal best
        if index in by_index:
            return by_index[index].outcome
        scale = index * step
        number = len(history)
        try:
            placed, in_source = place(scale, probed)
        except UnitRangeError as error:
            capacity_sum = isinstance(error, _CapacitySumRangeError)
            refusal = RangeRefusal(
                error.path,
                "capacity_sum" if capacity_sum else "amount",
                str(error),
                error.units * error.q
                if capacity_sum
                else as_fraction(cast(Number, error.value)),
                error.q,
                error.units,
            )
            return record(
                index, MaxScaleProbe(number, scale, "range", None, refusal, None)
            )
        if (failure := placed.failures.get(0)) is not None:
            return record(
                index,
                MaxScaleProbe(
                    number,
                    scale,
                    "failed",
                    None,
                    None,
                    replace(failure, in_source=in_source),
                ),
            )
        totals = _totals(placed, 0, excused)
        if totals.feasible and (best is None or scale > best.scale):
            best = placed
        return record(
            index,
            MaxScaleProbe(
                number,
                scale,
                "feasible" if totals.feasible else "infeasible",
                totals,
                None,
                None,
            ),
        )

    def unfinished(reason: str | MaxScaleProbe) -> MaxScaleAnalysis:
        failure = (
            ForwardingFailure("search", reason)
            if isinstance(reason, str)
            else reason.failure
        )
        assert failure is not None
        return MaxScaleAnalysis(None, None, None, tuple(history), None, failure, None)

    if physical is None and last is None:
        return MaxScaleAnalysis(None, None, "unbounded", (), None, None, None)

    # An upper bound from capacity cuts excludes every larger index, even
    # when route selection or admission makes feasibility nonmonotone.
    upper = physical + 1 if physical is not None else last
    assert upper is not None
    if last is not None:
        upper = min(upper, last)
    if (
        delivery is None
        and prepared._case_solver is None
        and _MAX_PROBES >= 2
        and upper > 2
        and physical is not None
    ):
        hint = ecmp_scale_hint(
            search_rosters.roster, job, excused, step, prepared.q, upper
        )
        if hint is not None and 0 <= hint < upper - 1:
            # Only ordinary placements establish the adjacent witnesses. A
            # miss must not spend any of the original search's probe budget.
            if probe(hint + 1) == "infeasible" and (
                not hint or probe(hint) == "feasible"
            ):
                upper = hint + 1
            else:
                history.clear()
                by_index.clear()
                best = None
    bound = None if upper == last else upper * step
    outcome = probe(upper)
    if outcome == "failed":
        return unfinished(by_index[upper])
    if outcome == "range":
        # The amounts and ingress capacities only grow with the grid index.
        # Locate the last representable offer before testing delivery.
        lower = 0
        while upper - lower > 1:
            if len(history) >= _MAX_PROBES:
                return unfinished(
                    "maximum scale was not established on the declared grid"
                )
            middle = (upper + lower) // 2
            outcome = probe(middle)
            if outcome == "failed":
                return unfinished(by_index[middle])
            if outcome == "range":
                upper = middle
            else:
                lower = middle
        upper = lower

    rates = tuple(
        as_fraction(parent.physical_volume) * step / prepared.q
        for parent in search_rosters.roster._expansion_template
        if parent.physical_volume > 0
    )

    def previous_offer(index: int) -> int:
        # Find the previous index at which any rounded parent offer changes.
        return max(((ceil(rate * index) - 1) // rate for rate in rates), default=0)

    def last_same_offer(index: int) -> int:
        return min(ceil(rate * index) // rate for rate in rates)

    chosen_index = upper
    rejected = 0
    while chosen_index:
        if chosen_index not in by_index and len(history) >= _MAX_PROBES:
            return unfinished("maximum scale was not established on the declared grid")
        outcome = probe(chosen_index)
        if outcome == "failed":
            return unfinished(by_index[chosen_index])
        if outcome == "feasible":
            break
        rejected += 1
        if monotone and rejected == 3:
            # Start just below the refusal, then grow the stride quickly
            # so bracketing stays cheap when the cut is far from the fit.
            low, high = 0, chosen_index
            candidate = previous_offer(high)
            stride = high - candidate
            while candidate:
                if len(history) >= _MAX_PROBES:
                    return unfinished(
                        "maximum scale was not established on the declared grid"
                    )
                outcome = probe(candidate)
                if outcome == "failed":
                    return unfinished(by_index[candidate])
                if outcome == "feasible":
                    low = candidate
                    break
                assert outcome == "infeasible"
                # Skipping an equal-offer interval can take a larger step
                # than requested when parent offers change at different rates.
                stride = 4 * max(stride, high - candidate)
                high = candidate
                candidate = last_same_offer(
                    max(0, min(high - stride, previous_offer(high)))
                )

            # Bisect between the last fit and the first index equivalent to
            # the last refusal. Try the end of each rounded offer so the
            # best index has actual placement totals even on very fine grids.
            high = previous_offer(high) + 1
            middle = (low + high) // 2
            if low == 0 and 0 < upper // 2 < high:
                # The stride went past zero. Keep the original midpoint if
                # it can still fit.
                middle = upper // 2
            while high - low > 1:
                if len(history) >= _MAX_PROBES:
                    return unfinished(
                        "maximum scale was not established on the declared grid"
                    )
                middle = last_same_offer(middle)
                outcome = probe(middle)
                if outcome == "failed":
                    return unfinished(by_index[middle])
                if outcome == "feasible":
                    low = middle
                else:
                    assert outcome == "infeasible"
                    high = previous_offer(middle) + 1
                middle = (low + high) // 2
            chosen_index = low
            # Model still requires an actual adjacent probe at this bound.
            bound = (chosen_index + 1) * step
            break
        # No routing input changes while all rounded parent offers agree.
        # Move to the first earlier index at which one of those offers drops.
        chosen_index = previous_offer(chosen_index)

    chosen = by_index.get(chosen_index)
    if last is not None and chosen_index == last:
        reason: _ScaleStop = "up_to"
    else:
        outcome = probe(chosen_index + 1)
        if outcome == "failed":
            return unfinished(by_index[chosen_index + 1])
        assert outcome in ("infeasible", "range")
        reason = "offer_range" if outcome == "range" else "resolution"
    best_probe = None if chosen is None else chosen.index
    if outputs != probed and best is not None:
        best, _ = place(best.scale, outputs)
    return MaxScaleAnalysis(
        None if chosen is None else chosen.scale,
        best_probe,
        reason,
        tuple(history),
        best,
        None,
        None if reason == "offer_range" else bound,
    )
