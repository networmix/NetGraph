"""Translate solver evidence to the model's typed result coordinates."""

from math import inf
from typing import Any, cast

import netlab_model as nm
import numpy as np

from ngraph.analysis.demands import mesh_pairs
from ngraph.analysis.flow_results import Unavailable
from ngraph.analysis.max_scale import _totals
from ngraph.frontend._outputs import _Edges
from ngraph.results import Termination


def _label(edges: _Edges, path) -> tuple[str, dict[str, Any]]:
    request = edges.request
    if path[:2] == ("network", "link_capacity") and len(path) >= 3:
        row = edges._model_link_rows[path[2]]
        return f"network.links.{request.model.links.addresses[row]}.capacity", {
            "link": nm.LinkEvidence(row)
        }
    if path and path[0] == "queries":
        return f"questions.{request.question}.{path[-1]}", {
            "question": request.question
        }
    names = request.model.demands.address(request.demands.rows)
    if path[:3] == ("request", "demands", "rate"):
        demand, tail = names[path[3]], ("rate",)
    elif path and path[0] == "demands" and len(path) > 3:
        if path[3:5] == ("forwarding", "routing"):
            declaration = request.forwarding_models[request.demands.forwarding[path[2]]]
            return ".".join(map(str, declaration.place(path[5:]).key_path)), {}
        demand, tail = names[path[2]], path[3:]
    elif path and path[0] == "demand" and len(path) > 2:
        demand, tail = path[1], path[2:]
    else:
        return ".".join(map(str, path)), {}
    return ".".join(map(str, ("demands", demand, *tail))), {"demand": demand}


def static_evidence(edges: _Edges, bound, outputs) -> nm.StaticEvidence:
    report = bound.units_report
    source = edges.request
    input_bound = split_bound = range_limit = None
    if (item := report.input_bound) is not None:
        label, references = _label(edges, item.path)
        input_bound = nm.InputBound(
            label, item.amount, item.q_upper_bound, item.met, **references
        )
    if (split := report.split_bound) is not None:
        label, references = _label(edges, split.path)
        group = (
            None
            if split.group is None
            else nm.QuestionReference(source.question)
            if split.group[0] == "queries"
            else nm.RosterReference(
                tuple(source.model.demands.address(source.demands.rows))
            )
        )
        split_bound = nm.SplitBound(
            split.capacity,
            split.nodes,
            split.directed_links,
            group,
            split.demands,
            split.tunnels,
            split.count,
            split.q_upper_bound,
            split.met,
            link=references.get("link"),
            capacity_label=label,
        )
    if (limit := report.range_limit) is not None:
        label, references = (
            ("topology.augmented_capacity_sum", {})
            if limit.kind == "capacity_sum"
            else _label(edges, limit.path or ())
        )
        range_limit = nm.RangeConstraint(
            limit.kind,
            label,
            limit.tested_q,
            limit.units_value,
            limit.exclusive_limit,
            limit.met,
            **references,
        )
    units = nm.UnitsReport(
        report.q,
        report.mode,
        report.precision,
        report.target_met,
        report.limited_by,
        report.achieved_precision,
        input_bound,
        split_bound,
        range_limit,
        report.augmented_capacity_sum_units,
        report.augmented_cost_sum,
        tuple(
            nm.WeightApproximation(
                ".".join(map(str, item.path)), item.max_relative_error
            )
            for item in report.weight_approximations
        ),
    )
    roster = bound.rosters.get(source.question)
    tables = None if roster is None else roster.controller_tables
    return nm.StaticEvidence(
        units,
        controller=None
        if tables is None
        else tuple(
            nm.ControllerTable(
                table.destination,
                tuple(
                    nm.ProgrammedRouter(
                        router.router,
                        tuple(
                            nm.MemberWeight(
                                cast(nm.DirectedEdge, edges.edge(member.edge)),
                                member.weight,
                            )
                            for member in router.members
                        ),
                    )
                    for router in table.programmed
                ),
                None
                if table.source_weights is None
                else tuple(
                    nm.SourceWeight(item.source, item.nominal_physical, item.weight)
                    for item in table.source_weights
                ),
            )
            for table in tables
        ),
        links=tuple(map(int, edges.link_rows))
        if (
            outputs.loads
            or outputs.edge_flows
            or outputs.edge_reservations
            or outputs.residual
        )
        else None,
    )


def _finite(value):
    return None if value is None or value == inf else int(value)


def capacity_row(edges: _Edges, row, outputs) -> nm.RowEvidence:
    if row is None:
        missing = nm.OutputUnavailable("inapplicable")
        calls = (
            dict.fromkeys(
                (
                    "call_delivered_units",
                    "delivery_delta_units",
                    "call_source_drop_units",
                    "call_undelivered_units",
                    "call_edge_drops",
                ),
                missing,
            )
            if outputs.calls
            else {}
        )
        return nm.RowEvidence(
            nm.RowDelivery(None, None, None, None, 0, 0, 0, 0, "not_run", **calls),
            edge_flows=missing if outputs.edge_flows else None,
        )
    edges = edges.on(row.topology)
    result = row.result
    drops = result.edge_drops
    calls = {}
    if outputs.calls:
        calls.update(
            call_delivered_units=result.call_delivered,
            delivery_delta_units=result.delivery_delta,
            call_source_drop_units=result.call_source_drops,
            call_undelivered_units=_finite(result.call_undelivered),
            call_edge_drops=tuple(
                (edges.read(edge), int(units)) for edge, units in result.call_edge_drops
            ),
        )
    requested = _finite(result.requested)
    return nm.RowEvidence(
        nm.RowDelivery(
            requested,
            result.offered,
            result.unadmitted,
            row.total_cost,
            result.admitted,
            result.delivered,
            result.source_drops,
            sum(units for _, units in drops),
            Termination(int(result.termination)).name.lower(),
            **calls,
        ),
        shortfall_units=None if requested is None else requested - result.delivered,
        edge_flows=nm.DenseReading(
            edges.directions(result.edge_flows),
            tuple(map(int, edges.link_rows)),
        )
        if outputs.edge_flows
        else None,
    )


def _placement_rows(
    edges: _Edges, native, case: int, outputs
) -> tuple[nm.RowEvidence, ...]:
    flow = native.outputs.edge_flows
    link_rows = tuple(map(int, edges.link_rows)) if flow is not None else ()
    pools = {
        entry.pair: entry.key
        for entry in edges._topology._ingresses
        if entry.pair is not None
    }
    sources = {}
    for ref in native.ingress:
        sources.setdefault((ref.owner, ref.tail), []).append(
            edges.nodes[edges._topology._public_names[ref.source]]
        )
    rows = []
    for pos, row in enumerate(native.rows):
        at = case, pos
        owners = tuple(
            pools[key]
            for keys in mesh_pairs(row, edges._topology)
            for key in keys
            if key in pools
        )
        pool = tuple(sorted(sources[owners[0]])) if owners else None
        requested, admitted, delivered = (
            int(getattr(native, field)[at])
            for field in ("requested", "admitted", "delivered")
        )
        reference = int(native._offered[at])
        cost = None if native.outputs.cost is None else native.outputs.cost[at]
        calls = {}
        if outputs.calls and (call := native.outputs.calls) is not None:
            calls.update(
                call_delivered_units=int(call.delivered[at]),
                delivery_delta_units=int(call.delivery_delta[at]),
                call_source_drop_units=int(call.source_drops[at]),
                call_undelivered_units=int(call.undelivered[at]),
                call_edge_drops=tuple(
                    (edges.edge(item.edge), item.units) for item in call.edge_drops[at]
                ),
            )
        rows.append(
            nm.RowEvidence(
                nm.RowDelivery(
                    requested,
                    requested if native.admission[pos] == "none" else None,
                    requested - admitted,
                    None if isinstance(cost, Unavailable) else cost,
                    admitted,
                    delivered,
                    int(native.source_drops[at]),
                    int(native.edge_drops[at]),
                    Termination(int(native.termination[at])).name.lower(),
                    **calls,
                ),
                pool,
                reference,
                reference - delivered,
                edge_flows=None
                if flow is None
                else nm.DenseReading(
                    flow.links[at].T,
                    link_rows,
                    ()
                    if flow.ingress is None
                    else tuple(
                        (cast(nm.PoolIngress, edges.edge(ref)), int(units))
                        for ref, units in zip(
                            native.ingress, flow.ingress[at], strict=True
                        )
                        if (ref.owner, ref.tail) in owners
                    ),
                ),
            )
        )
    return tuple(rows)


def _dense_placement_columns(edges, native, case, control) -> nm.PlacementRows:
    reference = native._offered[case]
    requested = native.requested[case]
    admitted = native.admitted[case]
    delivered = native.delivered[case]
    cost = native.outputs.cost
    if cost is None:
        cost = np.full(len(reference), None, dtype=object)
    else:
        cost = np.asarray(
            [None if isinstance(value, Unavailable) else value for value in cost[case]],
            dtype=object,
        )
    codes = native.termination[case]
    termination = np.empty(codes.shape, dtype=object)
    for code in np.unique(codes):
        termination[codes == code] = Termination(int(code)).name.lower()

    def hold(values, baseline):
        if baseline is not None and np.array_equal(values, baseline):
            return baseline
        owned = np.array(values, copy=True)
        owned.flags.writeable = False
        return owned

    readings = {
        "requested_units": requested,
        "offered_units": np.where(
            np.asarray(native.admission) == "none", requested, None
        ),
        "unadmitted_units": requested - admitted,
        "total_cost": cost,
        "admitted_units": admitted,
        "delivered_units": delivered,
        "source_drop_units": native.source_drops[case],
        "edge_drop_units": native.edge_drops[case],
        "termination": termination,
    }
    sources = {}
    if native.ingress:
        for ref in native.ingress:
            sources.setdefault((ref.owner, ref.tail), []).append(
                edges.nodes[edges._topology._public_names[ref.source]]
            )
    pools = (None,) * len(reference)
    if sources:
        owners = {
            entry.pair: tuple(sorted(sources[entry.key]))
            for entry in edges._topology._ingresses
            if entry.pair is not None and entry.key in sources
        }
        pools = tuple(
            next(
                (
                    owners[key]
                    for keys in mesh_pairs(row, edges._topology)
                    for key in keys
                    if key in owners
                ),
                None,
            )
            for row in native.rows
        )
    return nm.PlacementRows(
        {
            name: hold(values, None if control is None else control.delivery[name])
            for name, values in readings.items()
        },
        hold(reference, None if control is None else control.reference),
        hold(reference - delivered, None if control is None else control.shortfall),
        control.pools if control is not None and pools == control.pools else pools,
    )


def placement_evidence(
    edges: _Edges, native, case: int, outputs, excused, control: nm.PlacementRows | None
) -> nm.CaseEvidence:
    node_names = edges._topology._public_names
    link_rows = tuple(map(int, edges.link_rows))
    caps = native.dead_caps[case]
    dense = {}
    for field in ("edge_flows", "edge_reservations"):
        if (reading := getattr(native.outputs, field)) is not None:
            dense[field] = nm.DenseReading(reading.links[case].sum(axis=0).T, link_rows)
    if native.rows and native._case_residual is not None:
        dense["residual"] = nm.DenseReading(native._case_residual[case].T, link_rows)
    return nm.CaseEvidence(
        rows=_placement_rows(edges, native, case, outputs)
        if outputs.calls or native.outputs.edge_flows is not None
        else _dense_placement_columns(edges, native, case, control),
        totals=_totals(native, case, excused),
        dead_caps=nm.OutputUnavailable("scope")
        if isinstance(caps, Unavailable)
        else tuple(
            nm.DeadCap(
                str(node_names[cap.destination]),
                str(node_names[cap.router]),
                edges.group_names[node_names[cap.router]],
                cap.group,
                cap.cap,
            )
            for cap in caps
        ),
        **dense,
    )


def search_evidence(
    edges: _Edges, analysis, outputs, *, detailed: bool
) -> nm.CaseEvidence:
    history = []
    for probe in analysis.history:
        refusal = probe.range_refusal
        history.append(
            nm.ScaleProbe(
                probe.index,
                probe.scale,
                probe.outcome,
                probe.totals,
                None
                if refusal is None
                else nm.RangeRefusal(
                    "topology.augmented_capacity_sum"
                    if refusal.reason == "capacity_sum"
                    else _label(edges, refusal.path)[0],
                    refusal.reason,
                    refusal.message,
                    refusal.value,
                    refusal.q,
                    refusal.units,
                ),
                probe.failure,
            )
        )
    best = analysis.best
    assert analysis.stop_reason is not None
    return nm.CaseEvidence(
        rows=None
        if not detailed or best is None
        else _placement_rows(edges, best, 0, outputs),
        totals=None
        if not detailed or analysis.best_probe is None
        else history[analysis.best_probe].totals,
        search=nm.ScaleSearch(
            analysis.stop_reason,
            analysis.best_probe,
            tuple(history),
            bound=analysis.bound,
        ),
    )
