"""Single-ended ECMP inputs and publication shared by placement and scale searches."""

from dataclasses import replace
from itertools import chain

import netgraph_core as ngc
import numpy as np

from ngraph.analysis.meshes import MeshDelivery
from ngraph.analysis.placement_values import _Draw, _Evaluation, _publish
from ngraph.analysis.states import _LossIteration
from ngraph.model._typed_network import _read_only
from ngraph.model.demand import Mesh, ShortestPaths
from ngraph.results import Termination


def ecmp_rows(work, group):
    rows = []
    for i in group:
        row = work.roster.leaves[i]
        d = work.roster._demands[i]
        routing = d.config.routing
        if (
            row.forwarding.admission != "none"
            or not isinstance(row.forwarding.routing, ShortestPaths)
            or not isinstance(routing, ngc.ShortestPaths)
            or routing.allocation != ngc.RouteAllocation.EQUAL
            or not routing.multipath
            or not routing.parallel_edges
            or d.pool is not None
            or any(d._restrictions)
            or len(row.flow.sources) != 1
            or len(row.flow.destinations) != 1
        ):
            return None
        (a,), (b,) = d._native_endpoints
        if a == b:
            return None
        rows.extend((a, b, work.scope_of[i], work.reference[i]))
    return rows


def unpack(work, data, with_loads):
    """Restore priority labels, demand order and the physical link axes."""
    t = work.roster._topology
    failures = {
        i: _LossIteration(message, tuple(edges), reason).at(t, work.priorities[k])
        for i, (k, message, edges, reason) in data.failures.items()
    }
    loads = None
    if with_loads:
        loads = np.zeros(
            (len(data.index), len(work.scopes), t.graph.num_edges()), np.int64
        )
        case, scope, edge, units = data.loads.T
        loads[case, scope, edge] = units
        loads = loads[:, :, t.link_edges]
    order = np.argsort(list(chain.from_iterable(work.groups)))
    return order, failures, loads


def first_case(work, outputs, workers, data, order, failures, loads, case):
    """Publish a single placement from the first case, which also has per-edge losses."""
    t = work.roster._topology
    rows = []
    if 0 not in failures:
        amounts = data.values[data.index[0]][:, order].tolist()
        drops = [[] for _ in order]
        for j, e, n in data.drops.tolist():
            drops[j].append((e, n))
        for i, ask in enumerate(work.reference):
            delivery = MeshDelivery(
                amounts[0][i], amounts[1][i], tuple(drops[order[i]]), (), (), ()
            )
            rows.append(
                _Draw(
                    ask,
                    ask,
                    int(
                        Termination.NO_ROUTE
                        if amounts[1][i]
                        and not isinstance(work.roster.leaves[i].forwarding, Mesh)
                        else Termination.COMPLETE
                    ),
                    None,
                    delivery,
                    0,
                    work.roster._demands[i],
                )
            )
    value = _Evaluation(
        t,
        t.disabled,
        t.graph.edge_capacity_units(),
        tuple(rows),
        failure=failures.get(0),
    )
    flags = replace(outputs, loads=False, cost_distribution=False)
    result = _publish(work, workers, flags, (case,), [(0, value)])
    if outputs.loads:
        result = replace(
            result,
            outputs=replace(
                result.outputs,
                loads=_read_only(loads.sum(axis=1)),
                scope_loads=_read_only(loads),
            ),
        )
    return result


def ecmp_probe(work, job, outputs, workers):
    """The search owns its history and bounds. Only the single trial runs in Core."""
    t = work.roster._topology
    if (
        not work.groups
        or t.pool_heads
        or t.graph.num_edges() != t.link_edges.size
        or job.metrics
        or job.prefixes
        or job.marks
        or job.mark_nodes
        or np.any(~t.disabled.edge_allowed())
        or any(n > t.graph.edge_capacity_units()[e] for e, n in job.changes)
        or sum(work.reference) >= 1 << 62
    ):
        return None
    priorities = []
    for group in work.groups:
        rows = ecmp_rows(work, group)
        if rows is None:
            return None
        priorities.append((None, rows))
    cases = (
        [0],
        [v for i in job.nodes for v in (0, i)],
        [v for e in job.edges for v in (0, e)],
        [],
        [],
        [v for e, n in job.changes for v in (0, e, n)],
    )
    data = ngc.place_cases(
        t.graph,
        priorities,
        cases,
        order=range(t.graph.num_edges()),
        loads=([1], [0], [0]) if outputs.loads else None,
    )
    order, failures, loads = unpack(work, data, outputs.loads)
    return first_case(
        work, outputs, workers, data, order, failures, loads, job.record.pattern
    )
