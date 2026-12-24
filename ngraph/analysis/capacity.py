"""Compute the most traffic that the network can carry between each pair alone."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, NamedTuple

import netgraph_core as ngc
import numpy as np
from netlab_model import (
    ForwardingFailure,
    MarginalCostBin,
    MarginalCurve,
)
from numpy.typing import NDArray

from ngraph.analysis.cases import Case, case_groups, resolve_cases
from ngraph.analysis.demands import own_pairs
from ngraph.analysis.last_resort import mark_mask, te_config, te_destinations
from ngraph.analysis.states import _LossIteration, native_forwarding
from ngraph.analysis.topology import _intersect_exclusions
from ngraph.analysis.workers import (
    Workers,
    checked_workers,
    resolve_workers,
    schedule_cases,
)
from ngraph.model._typed_network import DirectedLink
from ngraph.model.demand import Flow
from ngraph.results import Termination
from ngraph.utils.values import own

if TYPE_CHECKING:
    from ngraph.analysis.flow_results import Outputs
    from ngraph.analysis.preparation import Prepared
    from ngraph.analysis.topology import _Topology

_MAX_FLOW = ngc.FlowPolicyConfig(
    routing=ngc.CentralizedTE(source_allocation=ngc.SourceAllocation.OPTIMIZED)
)


@dataclass(frozen=True)
class CapacityQuery:
    """How much the network carries between each pair of node groups, one pair at a time."""

    pairs: Iterable[Flow]

    def __post_init__(self) -> None:
        own(self, pairs=own_pairs(self.pairs))


@dataclass(frozen=True, slots=True, eq=False)
class PairFlow:
    """The flow of one pair in one case."""

    result: ngc.PlacementResult | SimpleNamespace
    """Core's result, or the same readings for paths that then met a failure."""
    topology: _Topology
    """Numbers the nodes and directions of `result`."""
    closed: NDArray[np.bool_] | None
    """Directions that the case or the transit rule closes to this pair, if a
    residual was asked for."""
    total_cost: int | None
    saturated_boundary: tuple[int, ...] | None
    cost_distribution: MarginalCurve | None
    """None also where the paths met a failure: the curve describes the source."""


class _Pair(NamedTuple):
    row: int
    sources: tuple[int, ...]
    targets: tuple[int, ...]
    barred: tuple[int, ...]


_Rows = tuple[PairFlow | None, ...]


def max_flows(
    prepared: Prepared,
    query: CapacityQuery,
    cases: Sequence[Case],
    outputs: Outputs,
    workers: Workers,
    deliveries: Sequence[Case | None] = (),
) -> tuple[tuple[_Rows, ForwardingFailure | None], ...]:
    """Return a row for each pair in each case, or why the case has none.

    A pair of equal ends has the row None. `deliveries` gives for each case the
    network that its paths meet, or None if they meet the one they were computed
    for. Traffic is not routed again there.
    """
    workers = resolve_workers(checked_workers(workers))
    topology = prepared._physical
    flows = tuple(query.pairs)
    pairs = tuple(
        _Pair(i, sources, targets, topology._barred_nodes(sources, targets))
        for i, flow in enumerate(flows)
        if flow.sources != flow.destinations
        for sources in (topology.native_nodes(flow.sources),)
        for targets in (topology.native_nodes(flow.destinations),)
    )
    pools = tuple(pair.targets for pair in pairs if len(pair.targets) > 1)
    jobs = resolve_cases(topology, cases, case_graphs=((topology, pools),))
    met = {
        i: resolve_cases(topology, (case,), replay=True)[0]
        for i, case in enumerate(deliveries)
        if case is not None
    }
    selected = ngc.OutputOptions(
        edge_flows=outputs.edge_flows,
        residual=outputs.residual or outputs.saturated_boundary_edges,
        edge_reservations=outputs.edge_reservations,
        by_source=outputs.by_source or bool(met),
        min_cut=outputs.min_cut,
        program=outputs.by_tunnel or bool(met),
    )
    answers: list[tuple[_Rows, ForwardingFailure | None]] = [((), None)] * len(jobs)
    for current, group in case_groups(topology, jobs, pools):
        transit = {
            nodes: current.graph.eligibility(excluded_nodes=nodes)
            for nodes in {pair.barred for pair in pairs}
            if nodes
        }
        # Only a change of metrics or endpoints numbers the directions anew.
        # The rows must not keep alive a graph that a case has for itself.
        numbering = (
            current if group[0][1].metrics or current._egress_edges else topology
        )
        for i, job in group:
            rows: list[PairFlow | None] = [None] * len(flows)
            mask = _intersect_exclusions(current, job.nodes, job.edges)
            masks = {
                nodes: ngc.Eligibility.intersect(mask, allowed)
                for nodes, allowed in transit.items()
            }
            try:
                results = _solve(
                    current, pairs, job, mask, masks, transit, selected, workers
                )
                closed = (
                    {
                        nodes: ~masks.get(nodes, mask).edge_allowed()
                        for nodes in {pair.barred for pair in pairs}
                    }
                    if outputs.residual
                    else {}
                )
                for pair, result in zip(pairs, results, strict=True):
                    rows[pair.row] = (
                        _met(
                            prepared,
                            topology,
                            current,
                            numbering,
                            pair,
                            result,
                            met[i],
                            outputs,
                        )
                        if i in met
                        else _row(
                            current,
                            numbering,
                            pair,
                            result,
                            masks.get(pair.barred, mask),
                            closed.get(pair.barred),
                            job.mark_nodes,
                            outputs,
                        )
                    )
            except _LossIteration as error:
                answers[i] = (), error.failure
            else:
                answers[i] = tuple(rows), None
    return tuple(answers)


def _solve(topology, pairs, job, mask, masks, transit, selected, workers):
    graph = topology.graph
    marks = mark_mask(graph, mask, job.marks)
    if job.mark_nodes:

        def one(pair):
            allowed = masks.get(pair.barred, mask)
            targets, config = te_destinations(
                topology,
                _MAX_FLOW,
                pair.targets,
                allowed,
                job.marks,
                job.mark_nodes,
                marks,
            )
            return native_forwarding(
                ngc.evaluate_demand,
                graph,
                pair.sources,
                targets,
                ngc.EvaluationOptions(config, eligibility=allowed, outputs=selected),
            )

        return schedule_cases(pairs, one, workers)
    return native_forwarding(
        ngc.evaluate_pairs,
        graph,
        tuple((pair.sources, pair.targets) for pair in pairs),
        ngc.EvaluationOptions(
            _MAX_FLOW if marks is None else te_config(_MAX_FLOW, marks),
            eligibility=mask,
            outputs=selected,
        ),
        per_pair_eligibility=tuple(transit.get(pair.barred) for pair in pairs)
        if transit
        else None,
        workers=workers,
    )


def _row(topology, numbering, pair, result, allowed, closed, marked, outputs):
    # Each unit to a marked end takes one more hop, which the network does not have.
    extra = (
        bool(topology._egress_edges)
        and len(pair.targets) > 1
        and not set(marked).isdisjoint(pair.targets)
    )
    cost = result.total_cost
    return PairFlow(
        result,
        numbering,
        closed,
        cost - result.delivered if extra and cost is not None else cost,
        _saturated_boundary(
            topology, pair, allowed, result.residual, topology._private_edges
        )
        if outputs.saturated_boundary_edges
        else None,
        MarginalCurve(
            "physical_network",
            tuple(
                MarginalCostBin(cost - extra, units)
                for cost, units in result.marginal_cost_curve or ()
            ),
        )
        if outputs.cost_distribution
        else None,
    )


def _saturated_boundary(topology, pair, allowed, residual, excluded):
    """Full directions out of the part of the network that the live sources reach."""
    live = [node for node in pair.sources if allowed.node_allowed()[node]]
    if not live:
        return ()
    ledger = ngc.FlowLedger(topology.graph)
    ledger.reset(residual)
    if excluded:
        allowed = topology._routing_mask(allowed, (), excluded)
    return tuple(ledger.saturated_boundary_edges(live, allowed))


def _met(prepared, base, topology, numbering, pair, result, job, outputs):
    """Send the flow over its own paths into the network of `job`."""
    from ngraph.analysis.placement import _replay_reactions

    ids = topology._edge_id_by_ref
    edges = tuple(ids[base.edge_refs[edge]] for edge in job.edges)
    mask = topology._routing_mask(
        _intersect_exclusions(topology, job.nodes, edges), pair.barred
    )
    allowed = mask.edge_allowed()
    changed = dict(job.changes)
    capacities = topology.graph.edge_capacity_units().copy()
    for edge, units in enumerate(base.graph.edge_capacity_units().tolist()):
        own_edge = ids[base.edge_refs[edge]]
        capacities[own_edge] = changed.get(edge, units) if allowed[own_edge] else 0
    replay = ngc.ForwardingReplay(
        result.program,
        tuple((source.source, source.admitted) for source in result.by_source),
    )
    (delivery,) = _replay_reactions(
        topology,
        prepared.network,
        job._replace(edges=edges),
        mask,
        capacities,
        capacities,
        (replay,),
    )
    carried = np.zeros_like(capacities)
    for edge, units in delivery.edge_flows:
        carried[edge] = units
    residual = capacities - carried
    # The sum can pass 64 bits.
    cost = sum(
        units * metric
        for units, metric in zip(
            carried.tolist(), topology._reported_costs.tolist(), strict=True
        )
    )
    return PairFlow(
        SimpleNamespace(
            requested=result.admitted,
            offered=result.admitted,
            unadmitted=0,
            admitted=result.admitted,
            delivered=delivery.delivered,
            source_drops=delivery.source_drops,
            edge_drops=delivery.edge_drops,
            termination=Termination.COMPLETE,
            edge_flows=carried,
            residual=residual,
            edge_reservations=None,
            min_cut=None,
            by_source=delivery.by_source,
            by_tunnel=delivery.by_tunnel,
            call_delivered=delivery.delivered,
            call_undelivered=result.admitted - delivery.delivered,
            delivery_delta=delivery.delivered,
            call_source_drops=delivery.source_drops,
            call_edge_drops=delivery.edge_drops,
        ),
        numbering,
        None,
        cost,
        _saturated_boundary(
            topology,
            pair,
            mask,
            residual,
            tuple(
                edge
                for edge, ref in enumerate(topology.edge_refs)
                if not isinstance(ref, DirectedLink) or not capacities[edge]
            ),
        )
        if outputs.saturated_boundary_edges
        else None,
        None,
    )
