"""Deliver capacity installations without solving the pair again."""

from dataclasses import dataclass, replace
from types import MappingProxyType, SimpleNamespace

import netgraph_core as ngc
import numpy as np

from ngraph._errors import InputError
from ngraph.analysis.cases import Case, resolve_cases
from ngraph.analysis.flow_results import Unavailable
from ngraph.analysis.meshes import MeshInstall
from ngraph.analysis.placement import Forwarding, _replay_reactions
from ngraph.analysis.placement_values import _program
from ngraph.analysis.states import _LossIteration
from ngraph.analysis.topology import _intersect_exclusions
from ngraph.analysis.workers import schedule_cases
from ngraph.model._typed_network import DirectedLink, SyntheticIngress
from ngraph.model.demand import CentralizedTE, ForwardingModel, ShortestPaths
from ngraph.results import (
    CaseResult,
    CaseState,
    Termination,
    _SelfPair,
)

_DEFAULT_CASES = (Case(),)


@dataclass(frozen=True)
class _InstalledPair:
    row: object
    replay: ngc.ForwardingReplay | MeshInstall
    requested: int
    unassigned: int
    barred: tuple[int, ...]


class _CapacityForwarding(Forwarding):
    __slots__ = ("_prepared", "_query", "_pairs")

    @property
    def rows(self):
        return tuple(self._query.pairs)

    @property
    def programs(self):
        return tuple(
            Unavailable("inapplicable")
            if isinstance(pair, _SelfPair)
            else pair.replay.program
            if isinstance(pair.replay, MeshInstall)
            else _program(pair.row._topology, pair.replay.program)
            for pair in self._pairs
        )

    def _evaluate(self, cases, outputs, workers):
        base = self._prepared._physical

        def finish(index, job):
            for pair in self._pairs:
                if not isinstance(pair, _SelfPair):
                    _capacity_replay_target(pair, base, job, check_index=index)
            return job

        # Without a written source reduction the installed physical capacities
        # are the prepared ones, which the ordinary case checks already bound.
        jobs = resolve_cases(
            base,
            cases,
            replay=True,
            finish_replay_case=finish if self.case.capacities else None,
        )

        def evaluate(job):
            try:
                rows = tuple(
                    pair
                    if isinstance(pair, _SelfPair)
                    else self._deliver(pair, base, job, outputs)
                    for pair in self._pairs
                )
            except _LossIteration as error:
                state = CaseState((), None, error.failure)
            else:
                state = CaseState(rows, None)
            return CaseResult(job.record, MappingProxyType({"converged": state}))

        return schedule_cases(jobs, evaluate, workers)

    def _deliver(self, pair, base, job, outputs):
        row = pair.row
        topology = row._topology
        graph = topology.graph
        mask, available = _capacity_replay_target(pair, base, job)
        allowed = mask.edge_allowed()
        if row._first_hops is None:
            (result,) = _replay_reactions(
                topology,
                self._prepared.network,
                job,
                mask,
                available,
                available,
                (pair.replay,),
            )
        else:

            def first_hops(_, replays, mask, free, repair, switch, **options):
                return (row._first_hops.deliver(graph, mask, free, repair),)

            (result,) = _replay_reactions(
                topology,
                self._prepared.network,
                job,
                mask,
                available,
                available,
                (pair.replay,),
                deliver_rows=first_hops,
            )
        flows = np.zeros_like(available)
        for edge, units in result.edge_flows:
            flows[edge] = units
        remaining = np.where(allowed, available - flows, 0)
        boundary = None
        if outputs.saturated_boundary_edges:
            boundary_mask = ngc.Eligibility.intersect(
                mask,
                graph.eligibility(
                    excluded_edges=tuple(
                        i
                        for i, ref in enumerate(topology.edge_refs)
                        if not isinstance(ref, DirectedLink) or not available[i]
                    )
                ),
            )
            live = tuple(
                topology.node_id_by_name[source]
                for source in row.endpoints.sources
                if mask.node_allowed()[topology.node_id_by_name[source]]
            )
            boundary = (
                ngc.FlowLedger(graph, remaining).saturated_boundary_edges(
                    live, boundary_mask
                )
                if live
                else []
            )
        policy = self._query.forwarding
        cost = None
        if (
            outputs.cost
            and isinstance(policy, ForwardingModel)
            and (
                isinstance(policy.routing, CentralizedTE)
                or isinstance(policy.routing, ShortestPaths)
                and policy.routing.allocation == "optimized"
            )
        ):
            cost = sum(
                int(a) * int(b)
                for a, b in zip(flows, topology._reported_costs, strict=True)
            )
        drops = result.source_drops + pair.unassigned
        readings = SimpleNamespace(
            requested=pair.requested,
            admitted=pair.requested,
            offered=pair.requested,
            unadmitted=0,
            delivered=result.delivered,
            source_drops=drops,
            edge_drops=result.edge_drops,
            termination=Termination.COMPLETE,
            edge_flows=flows,
            residual=remaining,
            edge_reservations=None,
            min_cut=None,
            saturated_boundary_edges=boundary,
            total_cost=cost,
            by_source=result.by_source,
            by_tunnel=result.by_tunnel,
            plan=None,
            call_delivered=result.delivered,
            call_undelivered=pair.requested - result.delivered,
            delivery_delta=result.delivered,
            call_source_drops=drops,
            call_edge_drops=result.edge_drops,
            routes_changed=False,
            weights_changed=False,
            reservations_changed=False,
        )
        return replace(
            row,
            result=readings,
            cost_distribution=None,
            unavailable_outputs={"cost_distribution": "unsupported_model"},
            _mesh_plan=None,
            _allowed=None,
        )


def _capacity_replay_target(pair, base, job, *, check_index=None):
    topology = pair.row._topology
    current = topology._edge_id_by_ref
    edges = tuple(current[base.edge_refs[edge]] for edge in job.edges)
    mask = topology._routing_mask(
        _intersect_exclusions(topology, job.nodes, edges), pair.barred
    )
    installed = topology.graph.edge_capacity_units()
    available = installed.copy()
    changed = dict(job.changes)
    allowed = mask.edge_allowed()
    physical = base.graph.edge_capacity_units()
    for edge, ref in enumerate(base.edge_refs):
        own = current[ref]
        units = changed.get(edge, int(physical[edge]))
        if check_index is not None and allowed[own] and units > installed[own]:
            raise InputError(
                ("cases", check_index, "capacities", ref.link, ref.from_),
                "target capacity exceeds installed capacity",
                units,
            )
        available[own] = units if allowed[own] else 0
    return mask, available


def install_capacity(prepared, query, case, rows):
    pairs = []
    for flow, row in zip(query.pairs, rows, strict=True):
        if isinstance(row, _SelfPair):
            pairs.append(row)
            continue
        result = row.result
        topology = row._topology
        barred = topology._barred_nodes(
            topology.native_nodes(flow.sources),
            topology.native_nodes(flow.destinations),
        )
        if row._mesh_install is not None:
            pairs.append(
                _InstalledPair(row, row._mesh_install, result.admitted, 0, barred)
            )
            continue
        ingress = tuple(
            i
            for i, ref in enumerate(topology.edge_refs)
            if isinstance(ref, SyntheticIngress)
        )
        injections = (
            tuple(
                (
                    topology._native_nodes[topology.edge_refs[i].source],
                    int(result.edge_flows[i]),
                )
                for i in ingress
            )
            if ingress
            else tuple((source.source, source.admitted) for source in result.by_source)
        )
        replay = ngc.ForwardingReplay(
            result.program, injections, synthetic_ingress=ingress
        )
        pairs.append(
            _InstalledPair(
                row,
                replay,
                result.admitted,
                result.admitted - sum(units for _, units in injections),
                barred,
            )
        )
    installed = object.__new__(_CapacityForwarding)
    for name, value in (
        ("case", case),
        ("_prepared", prepared),
        ("_query", query),
        ("_pairs", tuple(pairs)),
    ):
        object.__setattr__(installed, name, value)
    return installed


def finish_installations(prepared, query, cases, outputs, computed, deliveries):
    values = []
    forwardings = []
    for i, captured in enumerate(computed.cases):
        state = captured.states["converged"]
        if state.failure is not None:
            values.append(captured)
            forwardings.append(Unavailable("failed"))
            continue
        target = deliveries[i] if deliveries else None
        if not outputs.forwarding and target is None:
            values.append(captured)
            continue
        installed = install_capacity(prepared, query, cases[i], state.rows)
        if target is not None:
            (replayed,) = installed._evaluate((target,), outputs, 1)
            captured = replace(captured, states=replayed.states)
        values.append(captured)
        forwardings.append(installed)
    return (
        replace(computed, cases=tuple(values)),
        tuple(forwardings) if outputs.forwarding else None,
    )
