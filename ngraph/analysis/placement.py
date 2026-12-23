"""Compute a placement or deliver an installed forwarding without readmission."""

from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from fractions import Fraction
from functools import cached_property, partial
from itertools import groupby
from typing import TYPE_CHECKING, NamedTuple, cast

import netgraph_core as ngc
import numpy as np

from ngraph._errors import InputError, InputTypeError, UnitRangeError
from ngraph.analysis.cases import (
    Case,
    case_groups,
    check_case_sequence,
    resolve_cases,
)
from ngraph.analysis.delays import _DelayGroups
from ngraph.analysis.demands import (
    controller_refusal,
    query_roster,
    rebind_roster,
    roster_reference,
    roster_topology,
    scaled_expansion,
)
from ngraph.analysis.flow_results import (
    _DEFAULT_OUTPUTS,
    CapacityAnalysis,
    DeadCap,
    Outputs,
    PlacementAnalysis,
    Program,
    Unavailable,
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
    controlled_design_error,
    controlled_plan,
    controlled_sets,
)
from ngraph.analysis.meshes import (
    deliver as _deliver,
)
from ngraph.analysis.meshes import (
    place as _place_mesh,
)
from ngraph.analysis.next_hops import check_next_hops, roster_flows
from ngraph.analysis.placement_values import _Draw, _Evaluation, _program, _publish
from ngraph.analysis.states import _LossIteration, native_forwarding
from ngraph.analysis.topology import (
    _intersect_exclusions,
    _Topology,
)
from ngraph.analysis.workers import (
    Workers,
    checked_workers,
    resolve_workers,
    schedule_cases,
)
from ngraph.model._typed_network import DirectedLink, SyntheticIngress
from ngraph.model.demand import (
    Flow,
    ForwardingModel,
    Mesh,
    PinnedDAG,
    PinnedRoutes,
    WCMPController,
)
from ngraph.results import ExpansionAccounting, Leaf, ResolvedDemand, Roster
from ngraph.utils.values import Number, physical_amount
from ngraph.utils.values import address_order as _address

if TYPE_CHECKING:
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


@dataclass(frozen=True)
class _CapturedPriority:
    placement: ngc.PriorityPlacement
    programs: tuple[ngc.ForwardingProgram | None, ...]
    _topology: _Topology = field(repr=False)
    _leaves: tuple[Leaf, ...] = field(repr=False)
    _ingresses: tuple[tuple[int, ...], ...] = field(repr=False)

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
    """A retained installation, bound to its source graph and injections."""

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
    def rows(self) -> tuple[Leaf | Flow, ...]:
        """The placement leaves or capacity pairs in result order."""
        return self._work.roster.leaves

    @property
    def programs(self) -> tuple[Program | Unavailable, ...]:
        """The public program of each row on the source case."""
        programs: dict[int, Program | Unavailable] = {}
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
    ) -> PlacementAnalysis | CapacityAnalysis:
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


def _check_delay_column(prepared: Prepared, requested: bool) -> None:
    if requested and prepared.network.link_delay is None:
        raise InputError(
            ("network", "link_delay"), "required for delivered path delay", None
        )


def _describe(prepared, roster, scale, reference, accounting):
    rows = roster.leaves
    ranks = sorted(
        range(len(rows)), key=lambda i: (_address(rows[i].demand), rows[i].branch)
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
    return _Roster(
        prepared,
        roster,
        scale,
        reference,
        accounting,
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
        down.issuperset(row.flow.sources) or down.issuperset(row.flow.destinations)
        for row in rows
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
):
    workers = _run_options(outputs, workers)
    check_case_sequence(cases)
    roster = query_roster(prepared, query.demands)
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
        amounts, accounting = scaled_expansion(roster, query.scale, prepared.q)
        if search_rosters is None:
            topology = roster_topology(prepared, roster, query.scale)
        else:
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
    )
    terminal_pools = _terminal_pools(roster)
    jobs = _placement_cases(topology, cases, roster, terminal_pools)
    if check_weights:
        check_next_hops(topology, jobs, roster_flows(roster))

    def evaluated(executor):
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
        return publish(
            work,
            workers,
            outputs,
            tuple(job.record.pattern for job in jobs),
            evaluated(executor),
        )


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


def replace_matrix(
    ledger: ngc.FlowLedger,
    policies: Sequence[ngc.FlowPolicy],
    requests: Sequence[int],
    outputs: ngc.OutputOptions | None = None,
) -> tuple[ngc.PlacementResult, ...]:
    """Remove the whole previous matrix, then submit full Replace requests once."""
    if len(policies) != len(requests):
        raise InputError(
            ("requests",),
            "requests must align with the stable policy roster",
            len(requests),
        )
    remove_policies(policies)
    actions = [
        ngc.Replace(policy, request)
        for policy, request in zip(policies, requests, strict=True)
    ]
    return tuple(
        ngc.apply_actions(ledger, actions, mode=ngc.BatchMode.ORDERED, outputs=outputs)
    )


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
            DeadCap(
                topology._public_id_by_name[cap.destination],
                topology._public_id_by_name[cap.router],
                cap.group,
                cap.cap,
            )
            for table in (tables or {}).values()
            for cap in table.dead_caps
        )
    return tuple(entries), caps


def _compute_case(work, roster, topology, job, *, outputs, delay_groups=None):
    graph = topology.graph
    mask = _intersect_exclusions(topology, job.nodes, job.edges)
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
    rows = roster.leaves
    demands = roster._demands
    active_demands = list(demands)
    evaluation: dict[int, _Draw] = {}
    installed = []
    unassigned = [0] * len(rows)
    try:
        for group_index, group in enumerate(work.groups):
            lossy = rows[group[0]].forwarding.admission == "none"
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
            requested = tuple(work.reference[i] for i in group)
            endpoints = tuple(active_demands[i]._native_endpoints for i in group)
            mesh_batch = any(isinstance(rows[i].forwarding, Mesh) for i in group) and (
                len(group) > 1
                or isinstance(entries[group[0]][0].routing, ngc.DistributedTE)
                or any(len(end) > 1 for end in endpoints[0])
            )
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
            opts = ngc.OutputOptions(
                edge_flows=lossy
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
                sets, bindings, specs = (
                    controlled_sets(
                        topology,
                        bound_rows,
                        bound_demands,
                        _address,
                        mask,
                        marks,
                        job.mark_nodes,
                    )
                    if any(isinstance(row.forwarding, Mesh) for row in bound_rows)
                    else ({}, {}, {})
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
                        if demand.pool is not None and isinstance(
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
                try:
                    result = native_forwarding(
                        ngc.place_priority,
                        graph,
                        claims,
                        lsp_sets=sets,
                        service=available,
                        reservable=unreserved,
                        outputs=opts,
                    )
                except OverflowError as error:
                    refusal = controlled_design_error(
                        error,
                        topology,
                        specs,
                        bindings,
                        mask,
                        eligible,
                        policies,
                        requested,
                    )
                    if refusal is None:
                        raise
                    raise refusal from error
                available, unreserved = result.service, result.reservable
                native_rows = tuple(result.rows.values())
                if outputs.forwarding:
                    installed.append(
                        _CapturedPriority(
                            result,
                            tuple(row.program for row in native_rows),
                            topology,
                            bound_rows,
                            tuple(ingresses),
                        )
                    )
                plans = result.lsp_plans if outputs.plan and bindings else {}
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
                            controlled_plan(topology, row, bindings[j][0], plans, mesh)
                            if outputs.plan and isinstance(mesh, Mesh)
                            else None
                        ),
                        mesh_program=(
                            _program(topology, row.program)
                            if isinstance(rows[i].forwarding, Mesh)
                            and row.program is not None
                            else None
                        ),
                        shortest_costs=distances.get(i),
                        terminal_cost=active_demands[i] is not demands[i],
                    )
                continue
            if mesh_batch:
                draws, replays, carried, reserved = _place_mesh(
                    topology,
                    tuple(rows[i] for i in group),
                    tuple(active_demands[i] for i in group),
                    tuple(policies),
                    requested,
                    _address,
                    mask,
                    available,
                    unreserved,
                    opts,
                    outputs,
                    _as_replay,
                    remove_policies,
                    keep_holds=group_index + 1 < len(work.groups),
                    marks=marks,
                    marked_nodes=job.mark_nodes,
                )
                available = available - carried
                if reserved is not None:
                    unreserved = unreserved - reserved
                if outputs.forwarding:
                    installed.append(replays)
                for i, draw in zip(group, draws, strict=True):
                    evaluation[i] = replace(
                        draw,
                        shortest_costs=distances.get(i),
                        terminal_cost=active_demands[i] is not demands[i],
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
                    _as_replay(topology, demands[i], native, ask)
                    for i, native, ask in zip(group, setup, requested, strict=True)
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
                    delivered = native_forwarding(
                        ngc.replay_forwarding,
                        graph,
                        fixed,
                        capacities=available,
                        down=mask,
                        local_repair=devices,
                    )
                    carried = np.zeros_like(available)
                    for delivery in delivered:
                        for edge, units in delivery.edge_flows:
                            carried[edge] += units
                assert carried is not None
                available = available - carried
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
                        0
                        if replay is None
                        else admitted[j] - sum(units for _, units in replay.injections)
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
                        shortest_costs=distances.get(i),
                        terminal_cost=active_demands[i] is not demands[i],
                    )
            finally:
                remove_policies(owners)
    except _LossIteration as exc:
        return _Evaluation(topology, mask, available, (), failure=exc.failure)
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
    *,
    deliver_rows=_deliver,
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
        return deliver_rows(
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


def _replay_case(installed, job, outputs):
    topology = installed._topology
    work = installed._work
    mask, available = _placement_replay_target(installed, job)
    delivery_capacities = available.copy()
    network = work.prepared.network
    table: dict[int, _Draw] = {}
    try:
        for group, replays in zip(work.groups, installed._installations, strict=True):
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
            except ValueError as exc:
                if not isinstance(replays, _CapturedPriority) or str(exc) != (
                    "contended through-tail replay is not supported"
                ):
                    raise
                crossings = []
                tails = topology.graph.edge_destinations()
                for i, program in zip(group, replays.programs, strict=True):
                    row = work.roster.leaves[i]
                    if not isinstance(row.forwarding, Mesh) or program is None:
                        continue
                    targets = set(topology.native_nodes(row.flow.destinations))
                    for tunnel in program.tunnels:
                        for edge in (tunnel.edges or ())[:-1]:
                            through = int(tails[edge])
                            if through != tunnel.destination and through in targets:
                                crossings.append((i, tunnel.destination, through))
                if crossings and len({i for i, _, _ in crossings}) == 1:
                    i, tail, through = crossings[0]
                    row = work.roster.leaves[i]
                    names = topology.node_names
                    raise InputError(
                        ("demands", row.demand, *row.branch, "destinations"),
                        f"mesh {row.forwarding.name}: an LSP to tail {names[tail]} "
                        f"passes tail {names[through]} of the same combined destination. "
                        "Core cannot replay it as one claim on a congested direction. "
                        "Ask for the tails as separate demands or exclude the crossing",
                        tuple(
                            topology._public_names[node]
                            for node in row.flow.destinations
                        ),
                    ) from exc
                raise InputError(
                    ("outputs", "forwarding"),
                    f"{exc}. Ask for the tails as separate demands or exclude the crossing",
                    None,
                ) from exc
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
        return _Evaluation(topology, mask, available, (), failure=exc.failure)
    return _Evaluation(
        topology,
        mask,
        available,
        tuple(table[i] for i in range(len(installed.rows))),
        delivery_capacities=delivery_capacities,
    )
