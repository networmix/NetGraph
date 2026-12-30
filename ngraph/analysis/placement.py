"""Compute a placement or deliver an installed forwarding without readmission."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from fractions import Fraction
from functools import cached_property, lru_cache, partial
from itertools import groupby
from typing import TYPE_CHECKING, NamedTuple, cast

import netgraph_core as ngc
import numpy as np
from netlab_model import address_order, flow_excused

from ngraph._errors import InputError, InputTypeError, UnitRangeError
from ngraph.analysis.cases import (
    Case,
    case_groups,
    check_case_sequence,
    resolve_cases,
)
from ngraph.analysis.delays import _DelayGroups
from ngraph.analysis.demands import (
    _SearchRosters,
    controller_refusal,
    mesh_pairs,
    query_roster,
    rebind_roster,
    roster_reference,
    roster_topology,
    scaled_expansion,
)
from ngraph.analysis.flow_results import (
    _DEFAULT_OUTPUTS,
    Outputs,
    PlacementAnalysis,
    Program,
)
from ngraph.analysis.last_resort import (
    ShortestRoutes,
    hop_prefixes,
    mark_mask,
    te_config,
    te_destinations,
)
from ngraph.analysis.meshes import (
    HeadGroups,
    MeshInstall,
    bind_captured,
    controlled_plan,
    controlled_sets,
    lay_paths,
    set_demands,
    unassigned_units,
)
from ngraph.analysis.meshes import (
    deliver as _deliver,
)
from ngraph.analysis.meshes import (
    place as _place_mesh,
)
from ngraph.analysis.next_hops import check_next_hops, roster_flows
from ngraph.analysis.placement_batch import ecmp_probe
from ngraph.analysis.placement_values import _Draw, _Evaluation, _program, _publish
from ngraph.analysis.states import _LossIteration, native_forwarding
from ngraph.analysis.topology import (
    _intersect_exclusions,
    _Topology,
)
from ngraph.analysis.workers import (
    Workers,
    checked_workers,
    finished_cases,
    resolve_workers,
    schedule_cases,
)
from ngraph.model._typed_network import DirectedLink, SyntheticIngress
from ngraph.model.demand import (
    ForwardingModel,
    Mesh,
    PinnedDAG,
    PinnedRoutes,
    WCMPController,
    native_admission,
)
from ngraph.results import ExpansionAccounting, Leaf, ResolvedDemand, Roster
from ngraph.utils.values import LIMIT, Number, as_fraction, physical_amount

if TYPE_CHECKING:
    from ngraph.analysis.flow_results import TunnelPlan
    from ngraph.analysis.preparation import Prepared


@dataclass(frozen=True)
class PlacementQuery:
    """Place a roster at the given scale, computing independently on each case."""

    demands: str
    scale: Number = 1

    def __post_init__(self):
        object.__setattr__(
            self, "demands", roster_reference(self.demands, ("demands",))
        )
        object.__setattr__(
            self, "scale", physical_amount(self.scale, ("scale",), positive=True)
        )

    def run(
        self,
        prepared: Prepared,
        *,
        cases: Sequence[Case] = (Case(),),
        outputs: Outputs = _DEFAULT_OUTPUTS,
        workers: Workers = "auto",
    ) -> PlacementAnalysis:
        """Compute and evaluate a forwarding on every case in input order."""
        return _place(prepared, self, cases, outputs, workers)


@dataclass(frozen=True, slots=True, eq=False)
class _Roster:
    prepared: Prepared
    roster: Roster
    scale: Number
    reference: tuple[int, ...]
    accounting: tuple[ExpansionAccounting, ...]
    priorities: tuple[int, ...]
    groups: tuple[tuple[int, ...], ...]
    rank: tuple[int, ...]
    scopes: tuple[ForwardingModel | Mesh, ...]
    scope_of: tuple[int, ...]
    taken: Mapping[DirectedLink, int] | None = None
    """Units that are gone on directions before the first priority.

    Set when only the paths of meshes are asked for, without their delivery.
    """


@dataclass(frozen=True)
class _CapturedPriority:
    placement: ngc.PriorityPlacement
    programs: tuple[ngc.ForwardingProgram | None, ...]
    _topology: _Topology = field(repr=False)
    _leaves: tuple[Leaf, ...] = field(repr=False)
    _ingresses: tuple[tuple[int, ...], ...] = field(repr=False)
    _sets: tuple[tuple, ...] = field(repr=False)
    """The mesh, the sources and the tail of each LSP set, by its rank."""

    @cached_property
    def installs(self) -> tuple[ngc.ForwardingReplay | MeshInstall | None, ...]:
        """The claims with the units of every LSP, for heads that withdraw one."""
        return tuple(
            bind_captured(
                self._topology,
                leaf,
                native,
                leaf.forwarding.name if isinstance(leaf.forwarding, Mesh) else None,
                ingress,
            )
            for leaf, native, ingress in zip(
                self._leaves, self.placement.rows.values(), self._ingresses, strict=True
            )
        )

    @cached_property
    def heads(self) -> HeadGroups:
        return HeadGroups(self._topology, self.installs)


class _InstalledRow(NamedTuple):
    admitted: int
    termination: int
    unassigned: int


@dataclass(frozen=True, slots=True, eq=False, init=False)
class Forwarding:
    """The forwarding that a placement installed in one case.

    It stays bound to the network of that case and to the traffic it was computed
    for. Request it with `Outputs(forwarding=True)`.
    """

    case: Case
    _work: _Roster = field(repr=False)
    _base: _Topology = field(repr=False)
    _topology: _Topology = field(repr=False)
    _installations: tuple[
        _CapturedPriority | tuple[ngc.ForwardingReplay | MeshInstall, ...], ...
    ] = field(repr=False)
    _rows: tuple[_InstalledRow, ...] = field(repr=False)

    def __init__(self) -> None:
        raise InputTypeError(
            (), "retain a forwarding with Outputs(forwarding=True)", None
        )

    @classmethod
    def _create(cls, case, work, roster, topology, installations, rows):
        result = object.__new__(cls)
        base = work.roster._topology
        assert base is not None
        for key, value in zip(
            ("case", "_work", "_base", "_topology", "_installations", "_rows"),
            (
                case,
                work if roster is work.roster else replace(work, roster=roster),
                base,
                topology,
                installations,
                rows,
            ),
            strict=True,
        ):
            object.__setattr__(result, key, value)
        return result

    @property
    def rows(self) -> tuple[Leaf, ...]:
        """The placement leaves in result order."""
        return self._work.roster.leaves

    @property
    def programs(self) -> tuple[Program, ...]:
        """The forwarding of each row in the case that it was computed for."""
        programs: dict[int, Program] = {}
        for indices, installed in zip(
            self._work.groups, self._installations, strict=True
        ):
            values = (
                (
                    _program(
                        self._topology,
                        program,
                        by_set=isinstance(self._work.roster.leaves[i].forwarding, Mesh),
                    )
                    for i, program in zip(indices, installed.programs, strict=True)
                )
                if isinstance(installed, _CapturedPriority)
                else (
                    row.program
                    if isinstance(row, MeshInstall)
                    else _program(self._topology, row.program)
                    for row in installed
                )
            )
            programs.update(zip(indices, values, strict=True))
        return tuple(programs[i] for i in range(len(self.rows)))

    def _run(
        self,
        *,
        cases: Sequence[Case] = (Case(),),
        outputs: Outputs = _DEFAULT_OUTPUTS,
        workers: Workers = "auto",
    ) -> PlacementAnalysis:
        """Deliver the original injections using the installed programs."""
        workers = _run_options(outputs, workers)
        _check_delay_column(self._work.prepared, outputs.delay_distribution)
        if outputs.cost_distribution:
            raise InputError(
                ("outputs", "cost_distribution"),
                "installed forwarding replay does not expose final path attribution",
                True,
            )
        if outputs.forwarding:
            raise InputError(
                ("outputs", "forwarding"),
                "an installed forwarding does not route again",
                True,
            )
        base = self._base

        def finish(index, job):
            if base is not self._topology:
                current = self._topology._edge_id_by_ref
                job = job._replace(
                    edges=tuple(current[base.edge_refs[edge]] for edge in job.edges),
                    changes=tuple(
                        (current[base.edge_refs[edge]], units)
                        for edge, units in job.changes
                    ),
                )
            if self.case.capacities:
                _placement_replay_target(self, job, check_index=index)
            return job

        jobs = resolve_cases(base, cases, replay=True, finish_replay_case=finish)

        def evaluated(executor):
            for begin in range(0, len(jobs), workers):
                batch = jobs[begin : begin + workers]
                yield from enumerate(
                    schedule_cases(
                        batch,
                        partial(_replay_case, self, outputs=outputs),
                        workers,
                        executor=executor,
                    ),
                    begin,
                )

        with _case_workers(workers, len(jobs)) as executor:
            return _publish(
                self._work,
                workers,
                outputs,
                tuple(job.record.pattern for job in jobs),
                evaluated(executor),
                replay=True,
            )


def _case_workers(workers, count):
    """Keep one worker pool per run while retaining only one batch of results."""
    if workers == 1 or count < 2:
        return nullcontext()
    return ThreadPoolExecutor(max_workers=min(workers, count))


def _run_options(outputs, workers):
    if not isinstance(outputs, Outputs):
        raise InputTypeError(("outputs",), "expected Outputs", outputs)
    return resolve_workers(checked_workers(workers))


def _placement_workers(prepared: Prepared, roster: Roster, budget: int) -> int:
    # In _compute_case a priority without admission control or meshes builds,
    # evaluates and removes a native policy per leaf. Each short call releases
    # the GIL. Keep those loops together when they are the only work in a case.
    # A custom case solver and whole-priority calls can use the full budget.
    if (
        budget > 1
        and prepared._case_solver is None
        and all(
            row.forwarding.admission == "none" and not isinstance(row.forwarding, Mesh)
            for row in roster.leaves
        )
    ):
        return 1
    return budget


def _check_delay_column(prepared: Prepared, requested: bool) -> None:
    if requested and prepared.network.link_delay is None:
        raise InputError(
            ("network", "link_delay"), "required for delivered path delay", None
        )


class _PriorityOrder(NamedTuple):
    priorities: tuple[int, ...]
    groups: tuple[tuple[int, ...], ...]
    rank: tuple[int, ...]
    scopes: tuple[ForwardingModel | Mesh, ...]
    scope_of: tuple[int, ...]


class _ScaleRosters(_SearchRosters):
    """One search across cases, with fixed parent rates and quantum."""

    def __init__(self, prepared: Prepared, roster: Roster):
        super().__init__(prepared, roster)
        # Bound both the number of scales and the total retained rows. A large
        # expansion can bypass the cache. Only successful calls are retained.
        rows = len(roster._demands) + sum(
            1 + len(a.discards) for a in roster.accounting
        )
        self.expand = lru_cache(maxsize=min(32, 65536 // max(1, rows)))(
            partial(scaled_expansion, roster, q=prepared.q)
        )

    @cached_property
    def order(self):
        # Binding to a different graph preserves the physical plans and their
        # row order. Compute this lazily, after the first expansion and binding.
        return _priority_order(self.roster)


def _describe(
    prepared,
    roster,
    scale,
    reference,
    accounting,
    *,
    order: _PriorityOrder | None = None,
):
    if order is None:
        order = _priority_order(roster)
    return _Roster(prepared, roster, scale, reference, accounting, *order)


def _priority_order(roster) -> _PriorityOrder:
    rows = roster.leaves
    ranks = sorted(
        range(len(rows)), key=lambda i: (address_order(rows[i].demand), rows[i].branch)
    )
    rank = [0] * len(rows)
    for position, i in enumerate(ranks):
        rank[i] = position
    groups, priorities, scopes, scope_of = [], [], [], []
    named = {}
    for priority, indices in groupby(range(len(rows)), key=lambda i: rows[i].priority):
        group = tuple(sorted(indices, key=rank.__getitem__))
        priorities.append(priority)
        groups.append(group)
        first = rows[group[0]]
        for i in group:
            row = rows[i]
            if row.forwarding.admission != first.forwarding.admission:
                raise InputError(
                    ("demands", row.demand, *row.branch, "forwarding", "admission"),
                    f"priority {priority} mixes {first.demand} ({first.forwarding.name}, {first.forwarding.admission}) "
                    f"and {row.demand} ({row.forwarding.name}, {row.forwarding.admission})",
                    row.forwarding.admission,
                )
    for row in rows:
        forwarding = row.forwarding
        if isinstance(forwarding, ForwardingModel) and forwarding.name is not None:
            previous = named.setdefault(forwarding.name, row)
            if previous.forwarding != forwarding:
                raise InputError(
                    ("demands", row.demand, *row.branch, "forwarding"),
                    f"domain {forwarding.name} has different forwardings for {previous.demand} and {row.demand}",
                    forwarding.name,
                )
        if forwarding not in scopes:
            scopes.append(forwarding)
        scope_of.append(scopes.index(forwarding))
    return _PriorityOrder(
        tuple(priorities),
        tuple(groups),
        tuple(rank),
        tuple(scopes),
        tuple(scope_of),
    )


def _terminal_pools(roster):
    return tuple(
        demand._native_endpoints[1]
        for row, demand in zip(roster.leaves, roster._demands, strict=True)
        if not isinstance(row.forwarding, Mesh)
        and isinstance(demand.config.routing, ngc.CentralizedTE)
        and len(demand._native_endpoints[1]) > 1
    )


def _excused_leaves(rows, down):
    return tuple(
        flow_excused(row.flow.sources, row.flow.destinations, down) for row in rows
    )


def _placement_cases(
    topology, cases, roster, terminal_pools=None, *, use_ingress_offers=True
):
    if terminal_pools is None:
        terminal_pools = _terminal_pools(roster)
    return resolve_cases(
        topology,
        cases,
        case_graphs=((topology, terminal_pools),),
        use_ingress_offers=use_ingress_offers,
        pinned_residuals=tuple(
            (parent.base_id, cast(Sequence[Sequence[int]], routing.residual))
            for parent in roster._expansion_template
            if isinstance(routing := parent.policy.routing, (PinnedDAG, PinnedRoutes))
            and routing.residual is not None
        ),
    )


def _place(
    prepared,
    query,
    cases,
    outputs,
    workers,
    *,
    locate_scale=True,
    search_rosters=None,
    delay_groups: _DelayGroups | None = None,
    check_weights=True,
    offers: Sequence[Sequence[Number]] | None = None,
    case_offers: _CaseOffers | None = None,
    taken: Mapping[DirectedLink, int] | None = None,
    case_label: Callable[[int], str] | None = None,
):
    """Place the query's roster on every case.

    With `taken`, only lay the paths of the roster's meshes on what those units leave.

    `offers` gives each case its own offer of every demand, in declaration order.
    Pass one `case_offers` to all calls that place the same query, so that they
    share graphs and the paths laid for the forecast.
    """
    budget = _run_options(outputs, workers)
    check_case_sequence(cases)
    roster = query_roster(prepared, query.demands)
    workers = _placement_workers(prepared, roster, budget)
    _check_delay_column(
        prepared, outputs.delay_distribution or delay_groups is not None
    )
    if outputs.cost_distribution:
        for row in roster.leaves:
            if isinstance(row.forwarding.routing, WCMPController):
                raise InputError(
                    ("outputs", "cost_distribution"),
                    f"demand {row.demand!r}: WCMP controller tables do not expose final path attribution",
                    True,
                )
    try:
        if search_rosters is None:
            amounts, accounting = scaled_expansion(roster, query.scale, prepared.q)
            topology = roster_topology(prepared, roster, query.scale)
        else:
            amounts, accounting = search_rosters.expand(query.scale)
            roster = search_rosters.at_scale(query.scale)
            topology = roster._topology
            assert topology is not None
    except UnitRangeError as error:
        if not locate_scale:
            raise
        raise UnitRangeError(
            ("query", "scale"), error.reason, query.scale, error.q, error.units
        ) from error
    if topology is not roster._topology:
        roster = rebind_roster(prepared, topology, roster)
    work = _describe(
        prepared,
        roster,
        query.scale,
        tuple(amounts[row.id] for row in roster._demands),
        accounting,
        order=None if search_rosters is None else search_rosters.order,
    )
    if taken is not None:
        work = replace(work, taken=taken)
    terminal_pools = _terminal_pools(roster)
    if offers is not None or _forecast(roster):
        if case_offers is None:
            case_offers = _CaseOffers(prepared, query)
        if offers is None:
            offers = (case_offers.rates,) * len(cases)
    jobs = _placement_cases(
        topology, cases, roster, terminal_pools, use_ingress_offers=offers is None
    )
    if check_weights:
        check_next_hops(topology, jobs, roster_flows(roster))

    if (
        search_rosters is not None
        and len(jobs) == 1
        and offers is None
        and taken is None
        and delay_groups is None
        and prepared._case_solver is None
        and outputs == Outputs(loads=outputs.loads)
    ):
        result = ecmp_probe(work, jobs[0], outputs, budget)
        if result is not None:
            return result

    def evaluated(executor):
        if offers is not None:
            assert case_offers is not None
            yield from case_offers.evaluate(
                work,
                jobs,
                offers,
                terminal_pools,
                outputs,
                delay_groups,
                workers,
                executor,
            )
            return
        for variant, group in case_groups(
            topology,
            jobs,
            terminal_pools,
            variant_for=None if search_rosters is None else search_rosters.case,
        ):
            if variant is topology:
                bound = roster
            elif search_rosters is None:
                bound = rebind_roster(prepared, variant, roster)
            else:
                bound = search_rosters.bind(variant)
            solve = partial(
                _compute_case,
                work,
                bound,
                variant,
                outputs=outputs,
                delay_groups=delay_groups,
            )
            for begin in range(0, len(group), workers):
                batch = group[begin : begin + workers]
                results = schedule_cases(
                    tuple(job for _, job in batch), solve, workers, executor=executor
                )
                yield from (
                    (i, result) for (i, _), result in zip(batch, results, strict=True)
                )
                del results
            del solve, bound, variant

    with _case_workers(workers, len(jobs)) as executor:
        publish = (
            _publish
            if delay_groups is None
            else partial(_publish, delay_groups=delay_groups)
        )
        try:
            return publish(
                work,
                budget,
                outputs,
                tuple(job.record.pattern for job in jobs),
                evaluated(executor),
            )
        except (ValueError, RuntimeError) as error:
            position = vars(error).get("_placement_position")
            if case_label is not None and position is not None:
                error.args = (f"{case_label(position)}: {error}",)
            raise


def _forecast(roster) -> bool:
    return any(
        parent.policy.traffic_matrix == "forecast"
        for parent in roster._expansion_template
    )


@dataclass(frozen=True)
class _Laid:
    """The paths of one row, computed for the forecast in one failure state."""

    program: ngc.ForwardingProgram | None
    """None for a mesh whose LSPs were laid without admitting its forecast."""
    plan: TunnelPlan | None
    ingress: tuple[int, ...]
    sets: Mapping[tuple, ngc.ForwardingProgram]
    """The LSPs of each mesh and pair of a head and a tail in the row's priority."""


@dataclass(frozen=True)
class _Laying:
    """Collects the paths of the forecast while its priorities are placed."""

    unread: int
    """The first group from which on nothing reads what the admitted traffic leaves."""
    rows: dict[int, _Laid] = field(default_factory=dict)


class _CaseOffers:
    """Place each case's own offer. Cases share graphs and the paths of a failure state."""

    def __init__(self, prepared: Prepared, query: PlacementQuery):
        roster = query_roster(prepared, query.demands)
        parents = roster._expansion_template
        scale = as_fraction(query.scale)
        self.roster = roster
        self.rosters = _SearchRosters(prepared, roster)
        self.rates = tuple(
            as_fraction(parent.physical_volume) * scale for parent in parents
        )
        self.planned = self._units(
            tuple(
                rate * as_fraction(parent.policy.headroom)
                for rate, parent in zip(self.rates, parents, strict=True)
            )
        )
        self.forecast = tuple(
            row.forwarding.traffic_matrix == "forecast" for row in roster.leaves
        )
        kinds = {
            (row.priority, forecast)
            for row, forecast in zip(roster.leaves, self.forecast, strict=True)
            if isinstance(row.forwarding, Mesh)
        }
        self.mixed = {p for p, forecast in kinds if (p, not forecast) in kinds}
        """The priorities with LSPs laid for a forecast and LSPs laid for other demand."""
        # Admission control on paths laid for the same offer changes nothing.
        self.controlled = not self.mixed and all(
            row.forwarding.admission == "controlled"
            for row, forecast in zip(roster.leaves, self.forecast, strict=True)
            if forecast
        )
        self.laid: dict[tuple[int, Case], tuple[_Laid | None, ...] | _Evaluation] = {}

    def _units(self, rates: Sequence[Number]) -> tuple[int, ...]:
        """What each row offers when the demands offer these rates."""
        amounts, _ = scaled_expansion(self.roster, 1, self.rosters.prepared.q, rates)
        return tuple(amounts[row.id] for row in self.roster._demands)

    def evaluate(
        self,
        work,
        jobs,
        offers,
        terminal_pools,
        outputs,
        delay_groups,
        workers,
        executor,
    ):
        """Yield the position and evaluation of every case."""
        graphs: dict[int, tuple[_Topology, list[int]]] = {}
        for i, rates in enumerate(offers):
            topology = self.rosters.at_scale(1, rates)._topology
            assert topology is not None
            graphs.setdefault(topology.graph.uid(), (topology, []))[1].append(i)
        for topology, positions in graphs.values():
            for variant, group in case_groups(
                topology,
                tuple(jobs[i] for i in positions),
                terminal_pools,
                variant_for=self.rosters.case,
            ):
                items = tuple(
                    (
                        positions[at],
                        job,
                        replace(work, reference=self._units(offers[positions[at]])),
                    )
                    for at, job in group
                )
                yield from self._evaluate_group(
                    items,
                    self.rosters.bind(variant),
                    variant,
                    outputs,
                    delay_groups,
                    workers,
                    executor,
                )

    def _evaluate_group(
        self, items, bound, variant, outputs, delay_groups, workers, executor
    ):
        uid = variant.graph.uid()

        def needs_paths(units):
            return any(self.forecast) and not (
                self.controlled and units == self.planned
            )

        states = {}
        for _, job, work in items:
            key = uid, job.record.pattern
            if needs_paths(work.reference) and key not in self.laid:
                states[key] = job, replace(work, reference=self.planned)
        lay = partial(self._lay, bound, variant, outputs)
        keys = tuple(states)
        for i, laid in finished_cases(tuple(states.values()), lay, workers, executor):
            self.laid[keys[i]] = laid

        def solve(item):
            _, job, work = item
            laid = None
            if needs_paths(work.reference):
                laid = self.laid[uid, job.record.pattern]
                if isinstance(laid, _Evaluation):
                    return laid
            return _compute_case(
                work,
                bound,
                variant,
                job,
                outputs=outputs,
                delay_groups=delay_groups,
                laid=laid,
            )

        for i, result in finished_cases(items, solve, workers, executor):
            yield items[i][0], result

    def _lay(self, bound, variant, outputs, item):
        """Compute the paths of one failure state, or return its failed evaluation."""
        job, work = item
        # LSPs for a forecast do not change with the offer, so the others of a priority
        # get what they leave. Here that makes them a priority of their own.
        work = replace(
            work,
            groups=tuple(
                part
                for group, priority in zip(work.groups, work.priorities, strict=True)
                for part in (
                    [
                        tuple(i for i in group if self.forecast[i] is forecast)
                        for forecast in (True, False)
                    ]
                    if priority in self.mixed
                    else [group]
                )
            ),
        )
        laying = _Laying(self._unread(work, variant, outputs))
        planned = _compute_case(
            work,
            bound,
            variant,
            job,
            outputs=Outputs(plan=outputs.plan),
            laying=laying,
        )
        if planned.failure is not None:
            return planned
        for i in laying.rows:
            row = self.roster.leaves[i]
            if isinstance(row.forwarding, Mesh) and len(row.flow.destinations) > 1:
                names = variant._public_names
                raise InputError(
                    ("demands", row.demand, *row.branch, "destinations"),
                    f"mesh {row.forwarding.name} lays its LSPs for a forecast, and "
                    "Core cannot keep how the forecast split one demand between "
                    "several tails. Ask for the tails as separate demands",
                    tuple(names[node] for node in row.flow.destinations),
                )
        return tuple(laying.rows.get(i) for i in range(len(self.forecast)))

    def _unread(self, work, topology, outputs):
        """The first group from which on the forecast needs paths and no admission.

        A controller lays LSPs on what the plans of older ones leave, whatever these carry.
        So the admission of the last priorities is not read if all their rows are meshes on
        a forecast. It is needed before any other row, for plans, which tell what
        fits on the LSPs, for a row of several heads, which divides among those that
        reach the tail, and for a priority of 2^62 units or more: admission adds the
        claims of a set in wider numbers than a design for `place_lsp_sets` can have.
        """
        groups = work.groups

        def only_paths(i):
            row = self.roster.leaves[i]
            return (
                self.forecast[i]
                and isinstance(row.forwarding, Mesh)
                and sum(map(len, mesh_pairs(row, topology))) == 1
            )

        first = len(groups)
        while (
            first
            and not outputs.plan
            and all(only_paths(i) for i in groups[first - 1])
            and sum(work.reference[i] for i in groups[first - 1]) < LIMIT
        ):
            first -= 1
        return first


def remove_policies(policies: Sequence[ngc.FlowPolicy]) -> None:
    """Release every owner explicitly; destruction is not a cleanup operation."""
    for policy in policies:
        policy.remove()


def policy_roster(
    topology: _Topology,
    demands: Sequence[ResolvedDemand],
    mask: ngc.Eligibility,
    entries=None,
    ledger: ngc.FlowLedger | None = None,
) -> tuple[ngc.FlowLedger, tuple[ngc.FlowPolicy, ...]]:
    """Create one private ledger and stable policy identities for a case or series.

    ``entries`` give each demand its own (config, eligibility, request);
    otherwise every demand uses its declared config under ``mask``.
    Each policy further applies its demand's exclusions and transit rules.
    """
    if ledger is None:
        ledger = ngc.FlowLedger(topology.graph)
    owners = []
    if entries is None:
        entries = [(demand.config, mask, None) for demand in demands]
    leaf_masks = {}
    try:
        for demand, (config, eligibility, _) in zip(demands, entries, strict=True):
            sources, targets = demand._native_endpoints
            restrictions = demand._restrictions
            if any(restrictions):
                key = eligibility.uid(), restrictions
                if key not in leaf_masks:
                    leaf_masks[key] = topology._routing_mask(eligibility, *restrictions)
                eligibility = leaf_masks[key]
            policy = ngc.FlowPolicy(ledger, sources, targets, config, eligibility)
            try:
                owners.append(policy)
            except BaseException:
                policy.remove()
                raise
        return ledger, tuple(owners)
    except BaseException:
        remove_policies(owners)
        raise


def _as_replay(topology, demand, native, requested):
    program = native.program
    assert program is not None
    if demand.pool is None:
        injections = tuple(
            (source.source, source.admitted) for source in native.by_source
        )
        ingress = ()
    else:
        owner = demand.pool.head.owner, demand.pool._tail
        ingress = tuple(
            i
            for i, ref in enumerate(topology.edge_refs)
            if isinstance(ref, SyntheticIngress) and (ref.owner, ref.tail) == owner
        )
        injections = tuple(
            (
                topology._native_nodes[topology.edge_refs[i].source],
                int(native.edge_flows[i]),
            )
            for i in ingress
        )
        # An entry ingress is a physical injection point even when the path
        # drops traffic downstream. No path at all leaves traffic at the head.
        if (
            requested
            and sum(units for _, units in injections) == 0
            and not program.tunnels
        ):
            injections = ()
    return ngc.ForwardingReplay(program, injections, synthetic_ingress=ingress)


def _entries(roster, topology, mask, job, marks):
    setup = roster._setup
    tables = None
    entered = roster._demands
    if setup is not None:
        try:
            if job.nodes or job.edges:
                setup.check_case_tables(topology, roster)
            if roster.controller_tables is not None and job.record.kind == "failure":
                tables = setup.case_tables(
                    topology,
                    roster,
                    mask,
                    marks=marks,
                    context=f"case {job.record.id}",
                )
        except InputError as error:
            raise controller_refusal(roster, error) from error
    parents = {
        parent.base_id
        for parent in roster._expansion_template
        if isinstance(parent.policy.routing, WCMPController)
    }
    entries = []
    for demand in entered:
        if tables is not None and setup is not None and demand.base_id in parents:
            table = tables[demand.endpoints.destinations[0]]
            config = setup.leaf_config(
                topology, table, demand.endpoints, mask, barred=demand._barred_nodes
            )
            entries.append((config, topology.disabled, None))
        else:
            entries.append((demand.config, mask, None))

    caps = None
    if setup is not None and setup.scope == "group":
        caps = tuple(
            cap for table in (tables or {}).values() for cap in table.dead_caps
        )
    return tuple(entries), caps


def _compute_case(work, roster, topology, job, **options):
    try:
        return _compute(work, roster, topology, job, **options)
    except InputError as error:
        error._case_position = (None, int(job.record.id.removeprefix("case-")))
        raise
    except (ValueError, RuntimeError) as error:
        # Preserve structured refusals and retain the original native exception.
        if type(error) in (ValueError, RuntimeError):
            vars(error)["_placement_position"] = int(
                job.record.id.removeprefix("case-")
            )
        raise


def _compute(
    work,
    roster,
    topology,
    job,
    *,
    outputs,
    delay_groups=None,
    laid: tuple[_Laid | None, ...] | None = None,
    laying: _Laying | None = None,
):
    """Place one case, on the `laid` paths where a row has them.

    `laying` gets the paths for a forecast, so its priorities are controlled. The
    evaluation then has no rows.
    """
    graph = topology.graph
    mask = _intersect_exclusions(topology, job.nodes, job.edges)
    if work.prepared._case_solver is not None:
        return work.prepared._case_solver.evaluate(
            work, roster, topology, job, mask, outputs
        )
    marks = mark_mask(graph, mask, job.marks)
    entries, dead_caps = _entries(roster, topology, mask, job, marks)
    searches: dict[
        tuple[
            tuple[int, ...],
            tuple[tuple[int, int], ...],
            tuple[tuple[int, ...], tuple[int, ...]],
        ],
        ShortestRoutes,
    ] = {}
    available = unreserved = graph.edge_capacity_units()
    if work.taken is not None:
        available = available.copy()
        for edge, units in work.taken.items():
            i = topology._edge_id_by_ref[edge]
            available[i] = max(available[i] - units, 0)
    # What a controller may plan on: without the plans of older LSPs, whatever they carry.
    plannable = available
    rows = roster.leaves
    demands = roster._demands
    active_demands = list(demands)
    evaluation: dict[int, _Draw] = {}
    installed = []
    unassigned = [0] * len(rows)
    priority = 0
    try:
        for group_index, group in enumerate(work.groups):
            priority = rows[group[0]].priority
            if laying is not None and group_index >= laying.unread:
                lsps, plannable = lay_paths(
                    topology,
                    tuple(rows[i] for i in group),
                    tuple(demands[i] for i in group),
                    tuple(work.reference[i] for i in group),
                    mask,
                    available,
                    plannable,
                    marks,
                    job.mark_nodes,
                )
                laying.rows.update((i, _Laid(None, None, (), lsps)) for i in group)
                continue
            lossy = rows[group[0]].forwarding.admission == "none" and not (
                laying is not None
                and any(rows[i].forwarding.traffic_matrix == "forecast" for i in group)
            )
            policies = [entries[i] for i in group]
            distances = {}
            if marks is not None or job.mark_nodes or job.prefixes:
                for j, i in enumerate(group):
                    config, allowed, request = policies[j]
                    starts, targets = demands[i]._native_endpoints
                    if not isinstance(config.routing, ngc.ShortestPaths):
                        if isinstance(rows[i].forwarding, Mesh):
                            if marks is not None:
                                policies[j] = te_config(config, marks), allowed, request
                            continue
                        ends, config = te_destinations(
                            topology,
                            config,
                            targets,
                            allowed,
                            job.marks,
                            job.mark_nodes,
                            marks,
                        )
                        if ends != targets:
                            active_demands[i] = replace(
                                demands[i], _native_endpoints=(starts, ends)
                            )
                        policies[j] = config, allowed, request
                        continue
                    prefixes = hop_prefixes(config.routing, job.prefixes)
                    if marks is None and not any(
                        n in targets
                        for n in (*job.mark_nodes, *(n for n, _ in prefixes))
                    ):
                        continue
                    restrictions = demands[i]._restrictions
                    key = targets, prefixes, restrictions
                    if key not in searches:
                        searches[key] = ShortestRoutes(
                            graph,
                            topology._routing_mask(allowed, *restrictions),
                            marks,
                            targets,
                            prefixes,
                            job.mark_nodes,
                        )
                    routes = searches[key]
                    config, allowed, costs, selected = routes.bind(
                        config, allowed, starts, available
                    )
                    if outputs.cost_distribution:
                        distances[i] = (
                            routes.physical_costs(starts, selected)
                            if routes.prefixes
                            else costs
                        )
                    policies[j] = config, allowed, request
            terminal = {i for i in group if active_demands[i] is not demands[i]}
            paths: dict[int, _Laid] = {}
            if laid is not None:
                for j, i in enumerate(group):
                    if (row := laid[i]) is None:
                        continue
                    paths[j] = row
                    if isinstance(rows[i].forwarding, Mesh):
                        continue
                    assert row.program is not None
                    policies[j] = (
                        ngc.FlowPolicyConfig(
                            routing=ngc.Pinned(row.program),
                            admission=native_admission(rows[i].forwarding.admission),
                        ),
                        *policies[j][1:],
                    )
                    active_demands[i] = replace(
                        demands[i],
                        _native_endpoints=(
                            row.program.sources,
                            row.program.destinations,
                        ),
                    )
            laid_sets = {
                key: program
                for row in paths.values()
                for key, program in row.sets.items()
            }
            requested = tuple(work.reference[i] for i in group)
            mesh_batch = any(isinstance(rows[i].forwarding, Mesh) for i in group)
            cost_sources = cost_programs = False
            if outputs.cost_distribution:
                for i in group:
                    routing = entries[i][0].routing
                    if isinstance(routing, ngc.ShortestPaths):
                        cost_sources = True
                    else:
                        cost_programs = True
            delay = outputs.delay_distribution or (
                delay_groups is not None
                and any(rows[i].demand in delay_groups.memberships for i in group)
            )
            delay_sources = delay and any(
                isinstance(entries[i][0].routing, ngc.ShortestPaths) for i in group
            )
            # Some output reads the rows by source or by tunnel.
            described = (
                outputs.by_source
                or outputs.by_tunnel
                or outputs.forwarding
                or outputs.cost_distribution
                or delay
            )
            opts = ngc.OutputOptions(
                edge_flows=lossy
                or (outputs.cost and bool(paths))
                or outputs.edge_flows
                or delay_sources
                or (outputs.loads and len(work.scopes) > 1),
                edge_reservations=outputs.edge_reservations,
                by_source=lossy
                or outputs.by_source
                or outputs.forwarding
                or delay_sources
                or cost_sources,
                program=lossy
                or laying is not None
                or outputs.forwarding
                or outputs.plan
                or cost_programs
                or delay,
                min_cut=outputs.min_cut,
                residual=len(group) == 1
                and (outputs.residual or outputs.saturated_boundary_edges),
                saturated_boundary_edges=False,
            )
            if not lossy:
                bound_rows = tuple(rows[i] for i in group)
                bound_demands = tuple(active_demands[i] for i in group)
                eligible = tuple(
                    topology._routing_mask(allowed, *demand._restrictions)
                    for (_, allowed, _), demand in zip(
                        policies, bound_demands, strict=True
                    )
                )
                sets, bindings, specs, designs, parts = (
                    controlled_sets(
                        topology,
                        bound_rows,
                        bound_demands,
                        requested,
                        mask,
                        (available, unreserved, plannable),
                        marks,
                        job.mark_nodes,
                        laid_sets,
                    )
                    if any(isinstance(row.forwarding, Mesh) for row in bound_rows)
                    else ({}, {}, {}, {}, [])
                )
                claims, ingresses = {}, []
                for j, ((config, _, _), demand, allowed, ask) in enumerate(
                    zip(policies, bound_demands, eligible, requested, strict=True)
                ):
                    sources, targets = demand._native_endpoints
                    ingress = ()
                    if j in bindings:
                        sources = tuple(
                            topology.node_id_by_name[node]
                            for node in demand.endpoints.sources
                        )
                        targets = tuple(
                            topology.node_id_by_name[node]
                            for node in demand.endpoints.destinations
                        )
                        attached, ingress = bindings[j]
                    else:
                        attached = None
                        if j in paths:
                            ingress = paths[j].ingress
                        elif demand.pool is not None and isinstance(
                            config.routing, ngc.Pinned
                        ):
                            owner = demand.pool.head.owner, demand.pool._tail
                            ingress = tuple(
                                k
                                for k, ref in enumerate(topology.edge_refs)
                                if isinstance(ref, SyntheticIngress)
                                and (ref.owner, ref.tail) == owner
                            )
                    ingresses.append(ingress)
                    claims[j] = ngc.Claim(
                        sources,
                        targets,
                        ask,
                        config.routing,
                        eligibility=allowed,
                        lsp_sets=attached,
                        synthetic_ingress=ingress,
                    )
                result = native_forwarding(
                    ngc.place_priority,
                    graph,
                    claims,
                    lsp_sets=sets,
                    designs=designs,
                    service=available,
                    reservable=unreserved,
                    plannable=plannable,
                    outputs=opts,
                )
                native_rows = tuple(result.rows.values())
                plannable = result.plannable
                available, unreserved = result.service, result.reservable
                asked = (
                    set_demands(parts, tuple(specs.values()), result.lsp_plans)
                    if outputs.plan
                    else {}
                )
                if outputs.forwarding:
                    installed.append(
                        _CapturedPriority(
                            result,
                            tuple(row.program for row in native_rows),
                            topology,
                            bound_rows,
                            tuple(ingresses),
                            tuple(specs),
                        )
                    )
                for j, (i, ask, row) in enumerate(
                    zip(group, requested, native_rows, strict=True)
                ):
                    mesh = rows[i].forwarding
                    evaluation[i] = _Draw(
                        ask,
                        int(row.admitted),
                        int(row.termination),
                        row,
                        row,
                        0,
                        demands[i],
                        snapshot=available
                        if outputs.residual or outputs.saturated_boundary_edges
                        else None,
                        mesh_plan=(
                            paths[j].plan
                            if j in paths
                            else controlled_plan(
                                topology,
                                row,
                                tuple(specs.values()),
                                asked,
                                result,
                                bindings[j][0],
                                mesh,
                            )
                            if outputs.plan and isinstance(mesh, Mesh)
                            else None
                        ),
                        mesh_program=(
                            _program(topology, row.program)
                            if (outputs.cost_distribution or delay)
                            and isinstance(rows[i].forwarding, Mesh)
                            and row.program is not None
                            else None
                        ),
                        shortest_costs=distances.get(i),
                        terminal_cost=i in terminal,
                        laid=j in paths,
                    )
                if laying is not None:
                    programs = result.lsp_programs
                    lsps = {key: programs[rank] for rank, key in enumerate(specs)}
                    laying.rows.update(
                        (i, _Laid(row.program, evaluation[i].mesh_plan, ingress, lsps))
                        for i, row, ingress in zip(
                            group, native_rows, ingresses, strict=True
                        )
                        if rows[i].forwarding.traffic_matrix == "forecast"
                    )
                continue

            def as_replay(j, native, ask, group=group, paths=paths):
                i = group[j]
                if j not in paths:
                    return _as_replay(topology, demands[i], native, ask)
                return bind_captured(topology, rows[i], native, None, paths[j].ingress)

            if mesh_batch:
                draws, replays, carried, reserved, plannable = _place_mesh(
                    topology,
                    tuple(rows[i] for i in group),
                    tuple(active_demands[i] for i in group),
                    tuple(policies),
                    requested,
                    mask,
                    available,
                    unreserved,
                    plannable,
                    opts,
                    outputs,
                    as_replay,
                    remove_policies,
                    keep_holds=group_index + 1 < len(work.groups),
                    described=described,
                    marks=marks,
                    marked_nodes=job.mark_nodes,
                    laid=laid_sets,
                    paths_only=work.taken is not None,
                )
                available = available - carried
                if reserved is not None:
                    unreserved = unreserved - reserved
                if outputs.forwarding:
                    installed.append(replays)
                for j, (i, draw) in enumerate(zip(group, draws, strict=True)):
                    evaluation[i] = replace(
                        draw,
                        mesh_plan=paths[j].plan if j in paths else draw.mesh_plan,
                        shortest_costs=distances.get(i),
                        terminal_cost=i in terminal,
                        laid=j in paths,
                    )
                    if outputs.forwarding:
                        unassigned[i] = draw.unassigned
                continue
            ledger = ngc.FlowLedger(graph, available, reservation_baseline=unreserved)
            _, owners = policy_roster(
                topology,
                [active_demands[i] for i in group],
                mask,
                policies,
                ledger,
            )
            try:
                setup = tuple(
                    native_forwarding(
                        owner.replace
                        if isinstance(owner.config.routing, ngc.DistributedTE)
                        else owner.evaluate,
                        request,
                        outputs=opts,
                    )
                    for owner, request in zip(owners, requested, strict=True)
                )
                fixed = tuple(
                    as_replay(j, native, ask)
                    for j, (native, ask) in enumerate(
                        zip(setup, requested, strict=True)
                    )
                )
                admitted = requested
                if len(group) == 1:
                    # Setup already delivered the single full offer. It
                    # applies the planning eligibility, including pinned
                    # entries that never became live on this case.
                    delivered = setup
                    carried = setup[0].edge_flows
                else:
                    devices = range(graph.num_nodes())
                    delivered = (
                        _deliver(topology, fixed, mask, available, devices, ())
                        if any(isinstance(row, MeshInstall) for row in fixed)
                        else native_forwarding(
                            ngc.replay_forwarding,
                            graph,
                            cast(tuple[ngc.ForwardingReplay, ...], fixed),
                            capacities=available,
                            down=mask,
                            local_repair=devices,
                        )
                    )
                    carried = np.zeros_like(available)
                    for delivery in delivered:
                        for edge, units in delivery.edge_flows:
                            carried[edge] += units
                assert carried is not None
                available = available - carried
                plannable = np.maximum(plannable - carried, 0)
                snapshot = (
                    available.copy()
                    if (lossy or len(group) > 1)
                    and (outputs.residual or outputs.saturated_boundary_edges)
                    else None
                )
                # The next priority reads the ledger's actual holds, regardless
                # of whether per-row reservation arrays were requested.
                if group_index + 1 < len(work.groups):
                    unreserved = unreserved - ledger.reserved()
                if outputs.forwarding:
                    installed.append(fixed)
                for j, i in enumerate(group):
                    source = setup[j]
                    result = delivered[j]
                    replay = fixed[j]
                    pending = (
                        0 if replay is None else unassigned_units(replay, admitted[j])
                    )
                    unassigned[i] = pending
                    code = source.termination
                    evaluation[i] = _Draw(
                        requested[j],
                        admitted[j],
                        int(code),
                        source,
                        result,
                        pending if isinstance(result, ngc.ForwardingDelivery) else 0,
                        demands[i],
                        snapshot=snapshot,
                        mesh_plan=paths[j].plan if j in paths else None,
                        shortest_costs=distances.get(i),
                        terminal_cost=i in terminal,
                        laid=j in paths,
                    )
            finally:
                remove_policies(owners)
    except _LossIteration as exc:
        failure = exc.at(topology, priority)
        return _Evaluation(topology, mask, available, (), failure=failure)
    if laying is not None:
        return _Evaluation(topology, mask, available, ())
    draws = tuple(evaluation[i] for i in range(len(rows)))
    capture = (
        Forwarding._create(
            job.record.pattern,
            work,
            roster,
            topology,
            tuple(installed),
            tuple(
                _InstalledRow(draw.admitted, draw.termination, pending)
                for draw, pending in zip(draws, unassigned, strict=True)
            ),
        )
        if outputs.forwarding
        else None
    )
    return _Evaluation(
        topology,
        mask,
        available,
        draws,
        capture,
        dead_caps=dead_caps,
    )


def _signature(deliveries):
    return tuple(
        (
            row.delivered,
            row.source_drops,
            row.edge_drops,
            row.edge_flows,
            tuple(
                (x.source, x.admitted, x.delivered, x.source_drops, x.total_edge_drops)
                for x in row.by_source
            ),
            tuple(
                (
                    x.entry_id,
                    x.status if x.assigned else None,
                    x.assigned,
                    x.delivered,
                    x.total_edge_drops,
                )
                for x in row.by_tunnel
            ),
        )
        for row in deliveries
    )


def _replay_reactions(
    topology,
    network,
    job,
    mask,
    available,
    delivery_capacities,
    replays,
):
    graph = topology.graph
    changes = bool(job.nodes or job.edges)
    facts = tuple(
        tuple(fact[i] for i in topology._public_nodes)
        if fact is not None
        else (None,) * len(topology.node_names)
        for fact in (network.node_local_repair, network.node_switchover)
    )
    enabled = tuple(tuple(i for i, value in enumerate(fact) if value) for fact in facts)
    candidates = (
        (
            {
                int(graph.edge_sources()[edge])
                for edge in np.flatnonzero(~mask.edge_allowed())
            },
            set(range(len(network.node_names))),
        )
        if changes
        else (set(), set())
    )

    captured = isinstance(replays, _CapturedPriority)

    def deliver(repair, switch):
        if captured:
            switches = (
                ()
                if mask.edge_allowed().all()
                else replays.heads.switches(mask, repair, switch)
            )
            if switches is not None:
                return native_forwarding(
                    ngc.replay_forwarding,
                    graph,
                    replays.placement,
                    down=mask,
                    local_repair=repair,
                    switchover=switches,
                    capacities=available,
                )
        return _deliver(
            topology,
            replays.installs if captured else replays,
            mask,
            available,
            repair,
            switch,
            capacities=delivery_capacities,
            replaying=True,
        )

    results = deliver(*enabled)
    programs = (
        replays.programs if captured else tuple(replay.program for replay in replays)
    )
    for k, (fact, options) in enumerate(zip(facts, candidates, strict=True)):
        if k == 1 and not any(
            program is not None and program.tunnels for program in programs
        ):
            continue
        for index in sorted(options):
            if index >= len(fact) or fact[index] is not None:
                continue
            altered = list(enabled)
            altered[k] = (*altered[k], index)
            if _signature(deliver(*altered)) != _signature(results):
                key, description = (
                    ("node_local_repair", "repairs locally"),
                    ("node_switchover", "switches over failed LSPs"),
                )[k]
                raise InputError(
                    ("network", key, topology._public_nodes[index]),
                    f"state whether node {topology.node_names[index]} {description}",
                    None,
                )
    return results


def _placement_replay_target(installed, job, *, check_index=None):
    topology = installed._topology
    graph = topology.graph
    mask = _intersect_exclusions(topology, job.nodes, job.edges)
    available = graph.edge_capacity_units().copy()
    # Synthetic ingress belongs to the source case's injection, not to the
    # delivery case's outgoing physical capacity.
    for edge, units in job.changes:
        available[edge] = units
    if installed.case.capacities:
        work = installed._work
        base = installed._base
        original = base.graph.edge_capacity_units()
        installed_caps = graph.edge_capacity_units()
        allowed = mask.edge_allowed()
        modified = dict(job.changes)
        for edge, ref in enumerate(topology.edge_refs):
            if not isinstance(ref, DirectedLink):
                continue
            units = modified.get(edge, int(original[base._edge_id_by_ref[ref]]))
            if (
                check_index is not None
                and allowed[edge]
                and units > installed_caps[edge]
            ):
                raise InputError(
                    ("cases", check_index, "capacities", ref.link, ref.from_),
                    f"link {ref.link} from {topology._public_names[ref.from_]}: "
                    f"target capacity {Fraction(units) * work.prepared.q} exceeds "
                    f"installed capacity {Fraction(int(installed_caps[edge])) * work.prepared.q}",
                    units,
                )
            available[edge] = units if units <= installed_caps[edge] else 0
    return mask, available


def _contended_tails(topology, rows, replays):
    """Name the claim that has an LSP through one of its own tails.

    Core refuses any contended link that such a claim uses, so the LSP itself
    need not cross that link.
    """
    ends = topology.graph.edge_destinations()
    names = topology.node_names
    row, tail, through = next(
        (row, tunnel.destination, node)
        for rank, row in rows.items()
        for tunnel in replays.programs[rank].tunnels
        for node in (int(ends[e]) for e in (tunnel.edges or ())[:-1])
        if node != tunnel.destination
        and node in topology.native_nodes(row.flow.destinations)
    )
    return InputError(
        ("demands", row.demand, *row.branch, "destinations"),
        f"mesh {row.forwarding.name}: an LSP to tail {names[tail]} "
        f"passes tail {names[through]} of the same combined destination. "
        "Replay cannot keep the combined claim on a congested direction. "
        "Ask for the tails as separate demands or exclude the crossing",
        tuple(topology._public_names[node] for node in row.flow.destinations),
    )


def _replay_case(installed, job, outputs):
    try:
        return _replay(installed, job, outputs)
    except InputError as error:
        error._case_position = (None, int(job.record.id.removeprefix("case-")))
        raise


def _replay(installed, job, outputs):
    topology = installed._topology
    work = installed._work
    mask, available = _placement_replay_target(installed, job)
    delivery_capacities = available.copy()
    network = work.prepared.network
    table: dict[int, _Draw] = {}
    priority = 0
    try:
        for group, replays in zip(work.groups, installed._installations, strict=True):
            priority = work.roster.leaves[group[0]].priority
            try:
                results = _replay_reactions(
                    topology,
                    network,
                    job,
                    mask,
                    available,
                    delivery_capacities,
                    replays,
                )
            except ngc.ContendedThroughTailError as error:
                rows = {rank: work.roster.leaves[group[rank]] for rank in error.claims}
                raise _contended_tails(topology, rows, replays) from error
            for result in results:
                for edge, value in result.edge_flows:
                    available[edge] -= value
            snapshot = (
                available.copy()
                if outputs.residual or outputs.saturated_boundary_edges
                else None
            )
            captured = isinstance(replays, _CapturedPriority)
            for j, (i, result) in enumerate(zip(group, results, strict=True)):
                row = installed._rows[i]
                if captured:
                    count = row.admitted
                    program = replays.programs[j]
                else:
                    replay = replays[j]
                    count = (
                        replay.injected
                        if isinstance(replay, MeshInstall)
                        else sum(value for _, value in replay.injections)
                        + row.unassigned
                    )
                    program = (
                        None if isinstance(replay, MeshInstall) else replay.program
                    )
                table[i] = _Draw(
                    count,
                    row.admitted,
                    row.termination,
                    None,
                    result,
                    row.unassigned,
                    work.roster._demands[i],
                    program=program if outputs.by_tunnel else None,
                    snapshot=snapshot,
                )
    except _LossIteration as exc:
        failure = exc.at(topology, priority)
        return _Evaluation(topology, mask, available, (), failure=failure)
    return _Evaluation(
        topology,
        mask,
        available,
        tuple(table[i] for i in range(len(installed.rows))),
        delivery_capacities=delivery_capacities,
    )
