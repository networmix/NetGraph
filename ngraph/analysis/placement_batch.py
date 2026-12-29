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
from ngraph.results import ExpansionLeaf, Termination
from ngraph.utils.values import LIMIT, as_fraction


def _ecmp_pair(roster, i):
    row = roster.leaves[i]
    d = roster._demands[i]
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
    return a, b


def ecmp_rows(work, group):
    rows = []
    for i in group:
        ends = _ecmp_pair(work.roster, i)
        if ends is None:
            return None
        rows.extend((*ends, work.scope_of[i], work.reference[i]))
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
            controlled = work.roster.leaves[i].forwarding.admission == "controlled"
            delivery = MeshDelivery(
                amounts[0][i],
                0 if controlled else amounts[1][i],
                tuple(drops[order[i]]),
                (),
                (),
                (),
            )
            rows.append(
                _Draw(
                    ask,
                    amounts[0][i] if controlled else ask,
                    int(
                        Termination.NO_ROUTE
                        if amounts[1][i]
                        and not isinstance(work.roster.leaves[i].forwarding, Mesh)
                        else Termination.EXHAUSTED
                        if controlled and amounts[2][i]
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


def _unsupported(t, job):
    return (
        t.pool_heads
        or t.graph.num_edges() != t.link_edges.size
        or job.metrics
        or job.prefixes
        or job.marks
        or job.mark_nodes
        or np.any(~t.disabled.edge_allowed())
        or any(n > t.graph.edge_capacity_units()[e] for e, n in job.changes)
    )


def ecmp_probe(work, job, outputs, workers):
    """The search owns its history and bounds. Only the single trial runs in Core."""
    t = work.roster._topology
    if not work.groups or _unsupported(t, job) or sum(work.reference) >= LIMIT:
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


def ecmp_scale_hint(roster, job, excused, step, q, upper):
    """Estimate a grid index from full loads, then narrow it in whole units."""
    t = roster._topology
    g = t.graph
    size = g.num_edges()
    # On a single link the shared endpoint cut already gives the answer.
    if size <= 2 or _unsupported(t, job) or roster._setup is not None:
        return None
    rates = {}
    for parent in roster._expansion_template:
        if not isinstance(parent.root, ExpansionLeaf) or parent.root.discard_reason:
            return None
        rates[parent.root.id] = (
            as_fraction(parent.physical_volume) * step / q
        ).as_integer_ratio()

    rows, live = [], []
    for i, d in enumerate(roster._demands):
        ends = _ecmp_pair(roster, i)
        if ends is None:
            return None
        if excused[i]:
            # An excused flow must have no live prefix at any scale.
            if not any(node in job.nodes for node in ends):
                return None
            continue
        rows.extend((*ends, 0, 0))
        live.append(rates[d.id])

    # EdgeIds sort by source, cost, destination and input position. Feeding
    # back that order preserves parallel-edge ties. Zero reductions still
    # remove arcs. Positive reductions constrain the load, never the DAG.
    ceiling = (LIMIT - 1) // size
    if not live or sum(-(-n * upper // d) for n, d in rates.values()) > ceiling:
        return None
    graph = ngc.Graph(
        g.num_nodes(),
        g.edge_sources(),
        g.edge_destinations(),
        np.full(size, ceiling, np.int64),
        g.edge_costs(),
        g.resolution(),
    )
    limits = g.edge_capacity_units().tolist()
    for e, capacity in job.changes:
        limits[e] = capacity
    cases = (
        [0],
        [v for i in job.nodes for v in (0, i)],
        [v for e in job.edges for v in (0, e)],
        [],
        [],
        [v for e, n in job.changes if not n for v in (0, e, n)],
    )

    # With d equal exits, exit j gets floor((x+d-1-j)/d), nondecreasing
    # in x. Induct over the DAG and sum over priorities. Before the first
    # loss, every priority must fit its full load, in any service order.
    low, high, index = 0, upper + 1, upper
    stride = 1
    # Cap speculative work even on an arbitrarily fine grid. Use the ratio
    # only once. The rounded load can stay at capacity for many steps.
    for attempt in range(24):
        rows[3::4] = [-(-n * index // d) for n, d in live]
        data = ngc.place_cases(
            graph, [(None, rows)], cases, order=range(size), loads=([1], [0], [0])
        )
        if data.failures:
            return None
        if data.values[data.index[0]][1].any():
            return 0
        loads = data.loads.tolist()
        if all(load <= limits[e] for _, _, e, load in loads):
            low = index
        else:
            high = index
        if high - low == 1:
            return low
        if not attempt:
            estimate = min(index * limits[e] // load for _, _, e, load in loads)
            index = max(1, estimate)
        elif low and high < upper:
            index = (low + high) // 2
        else:
            index = min(low + stride, high - 1) if low else max(1, high - stride)
            stride *= 2
    return None
