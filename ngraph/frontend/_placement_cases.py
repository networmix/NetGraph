"""Pack measured, single-ended ECMP, LSP or controlled TE for a batch of failures."""

from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import replace
from fractions import Fraction
from functools import partial
from threading import Condition, Lock
from types import MappingProxyType

import netgraph_core as ngc
import netlab_model as nm
import numpy as np

from ngraph._errors import UnitRangeError, core_batch_case
from ngraph.analysis.cases import Case
from ngraph.analysis.costs import path_cost_report
from ngraph.analysis.meshes import _set_masks, _sets
from ngraph.analysis.placement import (
    _describe,
    _placement_cases,
    _run_options,
    scaled_expansion,
)
from ngraph.analysis.placement_batch import ecmp_rows, first_case, unpack
from ngraph.analysis.placement_values import (
    _cells,
    _readonly_cells,
)
from ngraph.analysis.units import required_units
from ngraph.frontend import _load_selection
from ngraph.frontend import _placement_reader as reader
from ngraph.frontend._capacity_refusal import case_location
from ngraph.frontend._controller import _prepare_round
from ngraph.frontend._outputs import _Edges
from ngraph.model._typed_network import _read_only
from ngraph.model.demand import CentralizedTE, Mesh

# The reference can be exercised alongside the batch in the same process.
_reference = ContextVar("reference_placement", default=False)


def _controlled_priorities(work):
    if work.roster._setup is not None:
        return None
    groups = []
    for group in work.groups:
        rows = []
        for i in group:
            d = work.roster._demands[i]
            routing = d.config.routing
            if (
                not isinstance(routing, ngc.CentralizedTE)
                or routing.source_allocation != ngc.SourceAllocation.OPTIMIZED
                or routing.tunnel_count is not None
                or routing.support is not None
                or routing.last_resort is not None
                or routing.prefer_headroom
                or d.pool is not None
                or any(d._restrictions)
                or isinstance(work.roster.leaves[i].forwarding, Mesh)
                or not isinstance(
                    work.roster.leaves[i].forwarding.routing, CentralizedTE
                )
            ):
                return None
            (a,), (b,) = d._native_endpoints
            if a == b:
                return None
            rows.extend((a, b, work.scope_of[i], work.reference[i]))
        groups.append(("controlled", rows))
    return groups


def _priorities(work):
    roster = work.roster
    t = roster._topology
    priorities = []
    for group in work.groups:
        demands = [roster._demands[i] for i in group]
        if any(not isinstance(roster.leaves[i].forwarding, Mesh) for i in group):
            rows = ecmp_rows(work, group)
            if rows is None:
                return None
            priorities.append((None, rows))
            continue
        sets, choices = _sets(t, [roster.leaves[i] for i in group], demands, None)
        if any(len(row) != 1 or len(row[0]) != 1 for row in choices.values()):
            return None
        masks = _set_masks(t, t.disabled, sets, tuple(d._restrictions for d in demands))
        indices = {key: i for i, key in enumerate(sets)}
        specs = []
        for key, spec in sets.items():
            routing = spec.config.routing
            if (
                spec.head == spec.tail
                or not isinstance(routing, ngc.CentralizedTE)
                or routing.tunnel_count is None
                or routing.support is not None
                or routing.source_weights is not None
                or routing.last_resort is not None
            ):
                return None
            specs.append(
                ngc.LspSet(spec.head, spec.tail, routing, eligibility=masks[key])
            )
        rows = []
        for j, i in enumerate(group):
            rows.extend(
                (indices[choices[j][0][0]], work.scope_of[i], work.reference[i])
            )
        priorities.append((specs, rows))
    return priorities


def _pairs(relation, mapping, ids, offset):
    """Expand only the affected rows, including both directions of a failed link."""
    cases = np.repeat(
        np.arange(len(relation.offsets) - 1) + offset, np.diff(relation.offsets)
    )
    positions = np.fromiter((mapping.get(i, -1) for i in relation.targets), np.int64)
    keep = positions >= 0
    values = np.asarray(ids)[positions[keep]]
    return (
        np.column_stack(
            (np.repeat(cases[keep], 2 if values.ndim == 2 else 1), values.ravel())
        )
        .ravel()
        .tolist()
    )


def _cases(request, work):
    t = work.roster._topology
    nodes, links = _Edges(work.prepared, request).case_rows
    changes = ([], [], [], [], [])
    controls = []
    counts = []
    for study_index, study in enumerate(request.studies):
        state, cases = request.states[study.state], study.cases
        start, count = len(controls), len(cases.causes)
        if (
            not count
            or cases.drop_nodes.offsets[-1]
            or cases.drop_links.offsets[-1]
            or any(cases.drop_edges)
            or state.metric
            or state.prefix_metric
        ):
            return None
        counts.append(count)
        controls.extend([start] * count)
        if (
            not any(cases.circuits)
            and not any(cases.edges)
            and not any(
                x.nodes or x.links or x.edges
                for x in (state.exclude, state.last_resort)
            )
        ):
            down = _pairs(cases.nodes, nodes, t._native_nodes, start)
            changes[0].extend(down)
            changes[3].extend(down)
            changes[1].extend(_pairs(cases.links, links, t.link_edges, start))
            continue
        conditions = tuple(
            reader._conditions(request, work.prepared, study_index, study)
        )
        jobs = _placement_cases(
            t, tuple(plan for plan, _, _ in conditions), work.roster
        )
        for i, (job, (_, delivery, down)) in enumerate(
            zip(jobs, conditions, strict=True), start
        ):
            if (
                delivery.dropped
                or job.metrics
                or job.prefixes
                or (
                    job.mark_nodes
                    and work.roster.leaves[0].forwarding.admission == "controlled"
                )
            ):
                return None
            for column, items in zip(
                changes[:4],
                (job.nodes, job.edges, job.marks, (t._native_nodes[v] for v in down)),
                strict=True,
            ):
                for value in items:
                    column.extend((i, value))
            for e, capacity in job.changes:
                if capacity > t.graph.edge_capacity_units()[e] or (
                    capacity
                    and any(
                        isinstance(s, Mesh)
                        and isinstance(s.routing, CentralizedTE)
                        and s.routing.prefer_headroom
                        for s in work.scopes
                    )
                ):
                    return None
                changes[4].extend((i, e, capacity))
    # Only the actual unmodified graph can supply Result.native.
    extra = int(any(column and column[0] == 0 for column in changes))
    if extra:
        controls = [0, *(i + 1 for i in controls)]
        for j, row in enumerate(changes):
            for k in range(0, len(row), 3 if j == 4 else 2):
                row[k] += 1
    return (controls, *changes), counts, extra


def _columns(asks, readings, index, control, ecmp):
    """Expose the native whole-column comparison in the Model leaf registry."""
    if control is None:
        request = _read_only(asks.copy())
        values = {
            "requested_units": request,
            "offered_units": request,
            "unadmitted_units": _read_only(np.zeros_like(asks)),
            "total_cost": _read_only(np.full(len(asks), None, object)),
            "admitted_units": request,
            "termination": _read_only(np.full(len(asks), "complete", object)),
        }
        pools = (None,) * len(asks)
    else:
        request = control.reference
        values = dict(control.delivery)
        pools = control.pools
    for j, key in enumerate(
        ("delivered_units", "source_drop_units", "edge_drop_units")
    ):
        if index[j] != -2:
            values[key] = _read_only(readings[j].copy())
    # Equal splitting loses at the source only when no route exists.
    # A controller mesh without a live tunnel still completed its setup.
    if ecmp is not None and index[1] != -2:
        missing = ecmp & (values["source_drop_units"] != 0)
        if control is None or not np.array_equal(
            missing, control.delivery["termination"] == "no_route"
        ):
            values["termination"] = _read_only(
                np.where(missing, "no_route", "complete").astype(object)
            )
    shortfall = (
        control.shortfall
        if index[0] == -2
        else _read_only(request - values["delivered_units"])
    )
    return nm.PlacementRows(MappingProxyType(values), request, shortfall, pools)


def _controlled_columns(asks, readings, costs, control):
    """The two refusal columns count unadmitted traffic, never drops."""
    delivered, missing, exhausted, _ = readings
    if control is None:
        zeros = _read_only(np.zeros_like(asks))
        values = {
            "requested_units": _read_only(asks.copy()),
            "offered_units": _read_only(np.full(len(asks), None, object)),
            "source_drop_units": zeros,
            "edge_drop_units": zeros,
        }
        pools = (None,) * len(asks)
    else:
        values = dict(control.delivery)
        pools = control.pools
    for name, column in (
        ("delivered_units", delivered),
        (
            "termination",
            np.where(
                missing, "no_route", np.where(exhausted, "exhausted", "complete")
            ).astype(object),
        ),
        ("total_cost", costs),
    ):
        if control is None or not np.array_equal(column, values[name]):
            values[name] = _read_only(column)
            if name == "delivered_units":
                values["unadmitted_units"] = _read_only(asks - delivered)
                values["admitted_units"] = values[name]
    return nm.PlacementRows(
        MappingProxyType(values),
        values["requested_units"],
        values["unadmitted_units"],
        pools,
    )


def _evidence(rows, totals, scopes, controlled=False):
    offered, sent, dropped, lost, _ = totals
    return nm.CaseEvidence(
        rows=rows,
        scope_totals=scopes,
        totals=nm.PlacementTotals(
            offered,
            sent,
            offered - sent if controlled else 0,
            0 if controlled else dropped,
            0 if controlled else lost,
            offered - sent,
            Fraction(sent, offered) if offered else Fraction(1),
            offered == sent,
        ),
        dead_caps=nm.OutputUnavailable("scope"),
    )


def _distributions(data, order):
    """The batch reports only delivered traffic, in priority order."""
    bounds = np.searchsorted(data.costs[:, 0], np.arange(len(data.index) + 1))

    def column(case):
        return data.costs[bounds[case] : bounds[case + 1], 1:]

    def readings(cells):
        rows = {}
        for row, cost, units in cells.tolist():
            bins = rows.setdefault(row, {})
            bins[cost] = bins.get(cost, 0) + units
        return tuple(path_cost_report(rows.get(row, {}), pooled=False) for row in order)

    return column, readings


def _result(
    request, work, outputs, workers, evidence, data, reader_edges, counts, extra
):
    roster, t = work.roster, work.roster._topology
    order, failures, loads = unpack(work, data, outputs.loads)
    public = np.argsort(t.link_edges.ravel())
    positions = reader._positions(request, roster.leaves)
    demands = np.array([i for i, _ in positions])
    leaf = {(x.demand, x.expansion): i for i, x in enumerate(request.leaves)}
    leaves = np.array([leaf[p] for p in positions])
    in_leaf_order = np.argsort(leaves)
    controlled = roster.leaves[0].forwarding.admission == "controlled"
    ecmp = np.array([not isinstance(row.forwarding, Mesh) for row in roster.leaves])
    ecmp = ecmp[in_leaf_order] if ecmp.any() else None
    ordered_positions = tuple(positions[k] for k in in_leaf_order.tolist())
    account = reader._accounting(request, work.accounting)
    healthy = first_case(
        work,
        replace(outputs, drops_by_edge=True),
        workers,
        data,
        order,
        failures,
        None if loads is None else loads[:1],
        Case(),
    )
    column = distributions = None
    grid = None

    def total_costs(i):
        result = np.full(len(order), 0 if outputs.cost else None, object)
        if outputs.cost:
            assert column is not None
            for row, cost, units in column(i).tolist():
                result[row] += cost * units
        return result[order]

    if controlled or outputs.cost_distribution:
        column, distributions = _distributions(data, order)
    if controlled and outputs.cost:
        healthy = replace(
            healthy,
            outputs=replace(
                healthy.outputs, cost=_readonly_cells(total_costs(0)[None, :])
            ),
        )
    if outputs.cost_distribution:
        assert distributions is not None and column is not None
        grid = _cells((1, len(order)))
        if 0 not in failures:
            grid[0] = distributions(column(0))
        healthy = replace(
            healthy,
            outputs=replace(healthy.outputs, cost_distribution=_readonly_cells(grid)),
        )
    if outputs.reference_cost:
        healthy = replace(healthy, reference_cost=reader._reference_costs(roster))
    totals = {}
    scope_index = [request.scope_keys.index(reader._scope_key(f)) for f in work.scopes]
    scope_totals = {}
    if evidence:
        for i, scope, offered, sent, source, edge, excused in data.totals.tolist():
            if scope == -1:
                totals[i] = (offered, sent, source, edge, excused)
            else:
                if i not in scope_totals:
                    scope_totals[i] = [(0, 0, 0, 0)] * len(request.scope_keys)
                scope_totals[i][scope_index[scope]] = (offered, sent, edge, source)
    studies = []
    start = extra
    asks = np.asarray(work.reference)
    ordered_asks = asks[in_leaf_order]
    for study, count in zip(request.studies, counts, strict=True):
        failed = {}
        costs = {}
        fullest = []
        cases = []
        control = None
        control_costs = None
        control_cost_column = None
        amounts = np.zeros((5, count, len(request.leaves)), np.int64)
        by_demand = np.zeros((5, count, len(request.demands.rows)), np.int64)
        for j in range(count):
            i = start + j
            if i in failures:
                failed[j] = failures[i]
                fullest.append(None)
                cases.append(None)
                continue
            e, used, cap, ties = data.fullest[i].tolist()
            fullest.append(
                None if e < 0 else nm.Fullest(reader_edges[public[e]], used, cap, ties)
            )
            if outputs.cost_distribution:
                assert (
                    grid is not None
                    and column is not None
                    and distributions is not None
                )
                cells = column(i)
                if control_cost_column is not None and np.array_equal(
                    cells, control_cost_column
                ):
                    assert control_costs is not None
                    costs[j] = control_costs
                else:
                    bins = grid[0] if i == 0 else distributions(cells)
                    costs[j] = tuple(
                        nm.OutputRow(demand, expansion, bins[k])
                        for k, (demand, expansion) in zip(
                            in_leaf_order, ordered_positions, strict=True
                        )
                    )
                if j == 0:
                    control_costs = costs[j]
                    control_cost_column = cells
            index = data.index[i]
            if not controlled and np.all(index == -2):
                amounts[:, j] = amounts[:, 0]
                by_demand[:, j] = by_demand[:, 0]
                if evidence:
                    cases.append(_evidence(control, totals[i], tuple(scope_totals[i])))
                continue
            columns = np.where(index == -2, data.index[start], index)
            readings = data.values[columns][:, order]
            delivered, source, edge, excused = readings
            values = np.stack(
                (asks - excused, delivered, edge, source - excused, excused)
            )
            amounts[:, j, leaves] = values
            np.add.at(by_demand[:, j].T, demands, values.T)
            if evidence:
                if controlled:
                    rows = _controlled_columns(
                        ordered_asks,
                        readings[:, in_leaf_order],
                        total_costs(i)[in_leaf_order],
                        control,
                    )
                else:
                    rows = _columns(
                        ordered_asks, readings[:, in_leaf_order], index, control, ecmp
                    )
                if j == 0:
                    control = rows
                cases.append(
                    _evidence(rows, totals[i], tuple(scope_totals[i]), controlled)
                )
        fields = {}
        a = b = None
        if loads is not None:
            scoped = reader.ScopeLoads(request, count)
            for k, scope in enumerate(work.scopes):
                scoped._units[:, scoped._index[reader._scope_key(scope)]] = loads[
                    start : start + count, k
                ]
            fields = scoped.fields()
            total = loads[start : start + count].sum(axis=1)
            a, b = _read_only(total[..., 0]), _read_only(total[..., 1])
        studies.append(
            nm.ResultStudy(
                study.name,
                tuple("failed" if j in failed else "ok" for j in range(count)),
                _read_only(by_demand[0]),
                _read_only(by_demand[1]),
                _read_only(by_demand[2]),
                _read_only(by_demand[3]),
                _read_only(by_demand[4]),
                a,
                b,
                account[0],
                account[1],
                account[2],
                account[3],
                case_outputs=nm.CaseOutputs(
                    count, failures=failed, cost_distribution=costs
                ),
                kind=study.kind,
                state=study.state,
                fullest=tuple(fullest),
                leaves=request.leaves,
                leaf_amounts=dict(zip(reader._NAMES, amounts, strict=True)),
                evidence=tuple(cases) if evidence else None,
                **fields,
            )
        )
        start += count
    return nm.Result(request.token, work.prepared.q, tuple(studies), native=healthy)


def placement(request, bound, query, outputs, workers, evidence, selection):
    """Return None only during preflight. Native exceptions are never retried."""
    if (
        _reference.get()
        or getattr(bound, "_case_solver", None) is not None
        or request.forwarding is not None
        or request.delay_bounds
        or request.demands.drawn_scales
        or not request.studies
        or outputs
        != type(outputs)(
            cost=outputs.cost,
            loads=outputs.loads,
            reference_cost=outputs.reference_cost,
            cost_distribution=outputs.cost_distribution,
        )
    ):
        return None
    roster = bound.rosters[query.demands]
    if not roster.leaves:
        return None
    admission = roster.leaves[0].forwarding.admission
    controlled = admission == "controlled"
    if admission not in ("controlled", "none") or any(
        row.forwarding.admission != admission
        or row.forwarding.traffic_matrix != "measured"
        or len(row.flow.sources) != 1
        or len(row.flow.destinations) != 1
        for row in roster.leaves
    ):
        return None
    t = roster._topology
    if (
        t.pool_heads
        or t.graph.num_edges() != t.link_edges.size
        # Each set already carries t.disabled, including zero-capacity edges.
        or np.any(~t.disabled.edge_allowed() & (t.graph.edge_capacity_units() != 0))
    ):
        return None
    try:
        amounts, accounting = scaled_expansion(roster, query.scale, bound.q)
    except UnitRangeError as error:
        raise UnitRangeError(
            ("query", "scale"), error.reason, query.scale, error.q, error.units
        ) from error
    reference = tuple(amounts[row.id] for row in roster._demands)
    if sum(reference) >= 1 << 62:
        return None
    work = _describe(bound, roster, query.scale, reference, accounting)
    priorities = _controlled_priorities(work) if controlled else _priorities(work)
    if priorities is None:
        return None
    packed = _cases(request, work)
    if packed is None:
        return None
    jobs, counts, extra = packed
    if controlled or any(sets is None for sets, _ in priorities):
        # These policies have no last-resort marks or per-row eligibility.
        if jobs[3] or np.any(~t.disabled.edge_allowed()):
            return None
    n = len(jobs[0])
    fullest = reader._FullestReader(request, bound)
    order = np.empty_like(fullest.order)
    order[t.link_edges.ravel()] = fullest.order
    loads = ([1] * n, [0] * n, [0] * n) if outputs.loads else None
    if selection is not None and not outputs.loads:
        loads = tuple([0] * extra + column for column in selection)
    budget = _run_options(outputs, workers)
    try:
        result = ngc.place_cases(
            t.graph,
            priorities,
            jobs,
            order=order,
            loads=loads,
            costs=outputs.cost_distribution or (controlled and outputs.cost),
            workers=min(n, budget, 8),
        )
    except (ValueError, RuntimeError) as error:
        if (failure := core_batch_case(error)) is not None:
            packed_position, detail = failure
            case = packed_position - extra
            where = f"question {request.question!r}"
            if case < 0:
                where += ", healthy reference"
            else:
                for study_index, count in enumerate(counts):
                    if case < count:
                        where = case_location(request, study_index, case)
                        break
                    case -= count
            error.args = (f"{where}: {detail}",)
        raise
    answer = _result(
        request,
        work,
        outputs,
        budget,
        evidence,
        result,
        fullest.edges,
        counts,
        extra,
    )

    if selection is None:
        return answer
    if outputs.loads:
        return _load_selection.from_full(answer, selection)
    return _load_selection.from_batch(
        request,
        answer,
        result,
        np.argsort(t.link_edges.ravel()),
        [reader._scope_key(f) for f in work.scopes],
        extra,
    )


def placement_result(
    request, bound, query, outputs, workers, *, evidence=False, selection=None
):
    batch = placement(request, bound, query, outputs, workers, evidence, selection)
    if batch is not None:
        return batch
    retained = (
        None
        if selection is None
        else _load_selection.Retained(selection, len(request.studies))
    )
    result = reader.placement_result(
        request,
        bound,
        query,
        outputs,
        workers,
        evidence=evidence,
        selected=retained,
    )
    if retained is None:
        return result
    return _load_selection.selected(result, retained.maps)


def _round_part(columns, settings, demands, unknown, loads):
    queries, prepared = _prepare_round(columns, settings, demands)
    t = prepared._topology
    down = t.graph.eligibility(excluded_edges=t.link_edges[list(unknown)].ravel())
    mask = ngc.Eligibility.intersect(t.disabled, down)
    raw = []
    positions = {}
    for priority, query in queries.items():
        roster = prepared.rosters[query.demands]
        if roster._topology is None or roster._topology.graph.uid != t.graph.uid:
            return None
        amounts, _ = scaled_expansion(roster, query.scale, prepared.q)
        sets, _ = _sets(t, roster.leaves, roster._demands, None)
        specs = []
        values = []
        for spec in sets.values():
            if len(spec.rows) != 1 or spec.head == spec.tail:
                return None
            row = spec.rows[0]
            demand = roster._demands[row]
            if any(demand._restrictions):
                return None
            positions[roster.leaves[row].demand] = len(positions)
            specs.append(
                ngc.LspSet(spec.head, spec.tail, spec.config.routing, eligibility=mask)
            )
            values.append(amounts[demand.id])
        outside = []
        for edge, traffic in loads.items():
            rate = sum(
                (Fraction(n) for older, n in traffic if older < priority), Fraction()
            )
            if rate:
                outside.extend(
                    (
                        t._edge_id_by_ref[edge],
                        required_units(rate, prepared.q, ("topology", "loads")),
                    )
                )
        raw.append((specs, values, outside))
    if len(positions) != len(demands) or sum(sum(v) for _, v, _ in raw) >= 1 << 62:
        return None
    return (t.graph, raw), tuple(positions[d.id] for d in demands), t.edge_refs


class ControllerBatch:
    """One question's local installations, keyed by complete ordered inputs."""

    _limit = 512

    def __init__(self, domain, meshes, *, reference, inputs):
        self._reference = partial(reference, domain, meshes)
        self._inputs = partial(inputs, domain, meshes)
        self._supported = not _reference.get() and all(
            isinstance(mesh.routing, CentralizedTE)
            and mesh.routing.support is None
            and mesh.routing.source_weights is None
            and mesh.traffic_matrix == "measured"
            and mesh.admission == "none"
            for mesh, _ in meshes.values()
        )
        self._installed = OrderedDict()
        self._pending = set()
        self._ready = Condition(Lock())

    def place(self, parts):
        if not self._supported or _reference.get():
            return tuple(self._reference(*key) for key in parts)
        # Reserve a round together, never wait while owning another miss.
        # Hold local references so eviction by a disjoint round is harmless.
        keys = set(parts)
        with self._ready:
            self._ready.wait_for(lambda: keys.isdisjoint(self._pending))
            held = {k: self._installed[k] for k in parts if k in self._installed}
            missing = dict.fromkeys(k for k in parts if k not in held)
            self._pending.update(missing)
        try:
            tasks = []
            for key in missing:
                task = _round_part(*self._inputs(*key))
                if task is None:
                    return tuple(self._reference(*item) for item in parts)
                tasks.append(task)
            if tasks:
                answer = ngc.lay_lsp_parts([part for part, _, _ in tasks])
                for key, (_, order, refs), paths in zip(
                    missing, tasks, answer, strict=True
                ):
                    held[key] = tuple(
                        tuple(tuple(refs[e].link for e in path) for path in paths[i])
                        for i in order
                    )
            result = tuple(held[key] for key in parts)
            with self._ready:
                for key in parts:
                    self._installed[key] = held[key]
                    self._installed.move_to_end(key)
                while len(self._installed) > self._limit:
                    self._installed.popitem(last=False)
            return result
        finally:
            with self._ready:
                self._pending.difference_update(missing)
                self._ready.notify_all()
