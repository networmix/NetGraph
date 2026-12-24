"""Named capacity questions evaluated directly by the native evaluators."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, cast

import netgraph_core as ngc

from ngraph._errors import InputError, InputPath, InputTypeError
from ngraph.analysis.cases import (
    Case,
    case_groups,
    check_case_sequence,
    resolve_cases,
)
from ngraph.analysis.demands import (
    materialization_failure,
    materialize_config,
    named_routes,
    own_pairs,
    pair_endpoints,
    pooled,
)
from ngraph.analysis.flow_results import _DEFAULT_OUTPUTS, CapacityAnalysis, Outputs
from ngraph.analysis.last_resort import (
    ShortestRoutes,
    hop_prefixes,
    mark_mask,
    te_config,
    te_destinations,
)
from ngraph.analysis.next_hops import WeightedFlow, check_next_hops, named_table
from ngraph.analysis.outputs import physical_result, required_outputs
from ngraph.analysis.states import _LossIteration, native_forwarding
from ngraph.analysis.topology import (
    _check_augmented_range,
    _check_prepared,
    _Ingress,
    _ingress_capacities,
    _intersect_exclusions,
)
from ngraph.analysis.units import check_amounts, question_inputs, required_units
from ngraph.analysis.validation import (
    check_capacity_readings,
    check_config,
    validate_model,
)
from ngraph.analysis.weights import WeightTable
from ngraph.analysis.workers import (
    Workers,
    schedule_cases,
)
from ngraph.model.demand import (
    CentralizedTE,
    DemandPolicy,
    DistributedTE,
    Flow,
    ForwardingModel,
    Mesh,
    PinnedDAG,
    PinnedRoutes,
    ShortestPaths,
    WCMPController,
)
from ngraph.results import (
    AnalysisMetadata,
    CaseResult,
    CaseState,
    Endpoints,
    OutputSelection,
    PoolHead,
    PoolMetadata,
    _CapacityCapture,
    _CapacityRow,
    _SelfPair,
)
from ngraph.utils.values import Number, own, physical_amount

if TYPE_CHECKING:
    from ngraph.analysis.preparation import Prepared


def _check_forwarding(forwarding: object, path: InputPath) -> None:
    if not isinstance(forwarding, DemandPolicy):
        raise InputTypeError(path, "write a ForwardingModel or a Mesh", forwarding)
    if isinstance(forwarding.routing, WCMPController):
        raise InputError(
            (*path, "routing"),
            "a controller programs a roster; ask a placement",
            forwarding.routing,
        )


@dataclass(frozen=True)
class CapacityQuery:
    """How much one model delivers for each ordered pair of node-index tuples.

    Cases are returned in caller order. The default is one healthy case.
    """

    pairs: Iterable[Flow]
    forwarding: ForwardingModel | Mesh
    offer: Number | None = None
    design_demand: Number | None = None

    def __post_init__(self) -> None:
        pairs = own_pairs(self.pairs)
        _check_forwarding(self.forwarding, ("query", "forwarding"))
        if self.forwarding.traffic_matrix == "forecast":
            raise InputError(
                ("query", "forwarding", "traffic_matrix"),
                "a capacity query has no forecast to compute paths for",
                "forecast",
            )
        if self.offer is not None:
            object.__setattr__(self, "offer", physical_amount(self.offer, ("offer",)))
        if self.design_demand is not None:
            object.__setattr__(
                self,
                "design_demand",
                physical_amount(self.design_demand, ("design_demand",)),
            )
        own(self, pairs=pairs)

    def run(
        self,
        prepared: Prepared,
        *,
        cases: Sequence[Case] = (Case(),),
        outputs: Outputs = _DEFAULT_OUTPUTS,
        workers: Workers = "auto",
    ) -> CapacityAnalysis:
        """Evaluate every independent pair on every case in caller order."""
        return _run_capacity(prepared, self, cases, outputs, workers)


def _run_capacity(
    prepared, query, cases, outputs, workers, capture=None, *, deliveries=()
):
    from ngraph.analysis.capacity_values import publish_capacity
    from ngraph.analysis.placement import _run_options

    workers = _run_options(outputs, workers)
    check_case_sequence(cases)
    _check_prepared(prepared)
    check_capacity_readings(outputs)
    keep = outputs.forwarding or any(delivery is not None for delivery in deliveries)
    native_outputs = ngc.OutputOptions(
        edge_flows=outputs.edge_flows
        or keep
        and any(pooled(pair.sources, query.forwarding) for pair in query.pairs),
        residual=outputs.residual,
        edge_reservations=outputs.edge_reservations,
        by_source=outputs.by_source or keep,
        min_cut=outputs.min_cut,
        saturated_boundary_edges=outputs.saturated_boundary_edges,
        program=keep or outputs.plan,
    )
    if outputs.by_tunnel:
        native_outputs = required_outputs(native_outputs, program=True)
    if outputs.saturated_boundary_edges:
        native_outputs = required_outputs(native_outputs, residual=True)
    computed = _collect_capacity(
        prepared,
        query,
        cases=cases,
        workers=workers,
        selected=native_outputs,
        costs=outputs.cost_distribution,
        keep_failures=True,
        keep_first_hops=keep,
    )
    in_source = (
        {
            i
            for i, case in enumerate(computed.cases)
            if deliveries[i] is not None
            and case.states["converged"].failure is not None
        }
        if capture is not None and keep and deliveries
        else set()
    )
    forwardings = None
    if keep:
        from ngraph.analysis.capacity_replay import finish_installations

        computed, forwardings = finish_installations(
            prepared, query, tuple(cases), outputs, computed, deliveries
        )
    return publish_capacity(
        prepared,
        query,
        tuple(cases),
        outputs,
        computed,
        None
        if capture is None
        else lambda i, rows, failure: capture(i, rows, failure, i in in_source),
        forwardings=forwardings,
    )


def evaluation_options(
    topology, config, offer, design, mask, outputs, *, path=("query",)
):
    return ngc.EvaluationOptions(
        config,
        eligibility=mask,
        outputs=outputs,
        offer=None
        if offer is None
        else required_units(offer, topology.q, (*path, "offer")),
        design_demand=None
        if design is None
        else required_units(design, topology.q, (*path, "design_demand")),
    )


def _capacity_ingress(query, path):
    field = "offer" if query.offer is not None else "design_demand"
    value = getattr(query, field) if query.forwarding.admission == "none" else None
    if value is None:
        return (*path, "pairs"), None
    return (*path, field), value


def _capacity_pools(query, index, pair, amount):
    sources = tuple(sorted(pair.sources))
    model = query.forwarding
    assert isinstance(model, Mesh)
    if len(pair.destinations) == 1:
        return (_Ingress(index, sources, amount),)
    return tuple(
        _Ingress(index, sources, amount, (model.name, sources, tail), tail)
        for tail in pair.destinations
    )


def _effective_offer(query, path):
    declaration = query.forwarding
    routing = declaration.routing
    design = query.design_demand
    if isinstance(declaration, Mesh):
        if isinstance(routing, DistributedTE) and design is None:
            raise InputError(
                (*path, "design_demand"), "DistributedTE requires a design demand", None
            )
    elif design is not None:
        raise InputError(
            (*path, "design_demand"), "only a mesh reads a design demand", design
        )
    if query.offer is not None or declaration.admission == "controlled":
        return query.offer
    if isinstance(declaration, Mesh) and design is not None:
        return design
    if isinstance(routing, ShortestPaths) and routing.allocation in (
        "equal",
        "weighted",
    ):
        return None
    raise InputError((*path, "offer"), "an uncontrolled capacity needs an offer", None)


def _capacity_pool_plans(query, path, node_count):
    """Private ingress layouts of the pairs whose written indices can bind."""
    at, value = _capacity_ingress(query, path)
    for index, pair in enumerate(query.pairs):
        if (
            pair.sources != pair.destinations
            and pooled(pair.sources, query.forwarding)
            and all(node < node_count for node in (*pair.sources, *pair.destinations))
        ):

            def at_quantum(q, i=index, pair=pair):
                offer = None if value is None else required_units(value, q, at)
                return _capacity_pools(query, i, pair, offer)

            yield index, ((*at, index) if value is None else at), value, at_quantum


def _capacity_ranges(topology, query, path):
    _check_capacity_amounts(query, topology.q, path)
    pools = {}
    for index, at, value, plan in _capacity_pool_plans(
        query, path, len(topology.node_names)
    ):
        caps, costs, outgoing = topology._graph_amounts
        ingresses = plan(topology.q)
        extra = _ingress_capacities(outgoing, ingresses)
        _check_augmented_range(topology.q, caps, costs, extra, at, value)
        pools[index] = (ingresses, at, value)
    return pools


def _capacity_work(prepared, query, path, pools_at_q=None):
    topology = prepared._physical
    if pools_at_q is None:
        pools_at_q = _capacity_ranges(topology, query, path)
    endpoints = pair_endpoints(query.pairs, topology._public_names, path)
    ordinary = []
    groups = []
    for index, (pair, ends) in enumerate(zip(query.pairs, endpoints, strict=True)):
        sources = topology.native_nodes(pair.sources)
        targets = topology.native_nodes(pair.destinations)
        if pair.sources == pair.destinations:
            continue
        if pooled(pair.sources, query.forwarding):
            pools, at, value = pools_at_q[index]
            own = prepared._graph_for(pools, at, value)
            metadata = PoolMetadata(PoolHead(index), ends.sources, pools[0].tail)
            groups.append(
                (
                    own,
                    metadata,
                    (index,),
                    (((own.pool_heads[pools[0].key],), targets),),
                )
            )
        elif isinstance(query.forwarding, Mesh) and len(pair.destinations) > 1:
            groups.append((topology, None, (index,), ((sources, targets),)))
        else:
            ordinary.append((index, (sources, targets)))
    if ordinary or not groups:
        groups.insert(
            0,
            (
                topology,
                None,
                tuple(i for i, _ in ordinary),
                tuple(pair for _, pair in ordinary),
            ),
        )
    return endpoints, groups


def _validate_capacity(prepared, query, path):
    endpoints, groups = _capacity_work(prepared, query, path)
    offer = _effective_offer(query, path)
    for graph, pool, positions, pairs in groups:
        config = bind_capacity(
            graph,
            query,
            endpoints,
            positions,
            None if pool is None else (pool.head.owner, pool._tail),
            prefix=path,
        )
        mask = graph.graph.eligibility(excluded_nodes=range(graph.graph.num_nodes()))
        options = evaluation_options(
            graph,
            config,
            offer,
            query.design_demand,
            mask,
            ngc.OutputOptions(),
            path=path,
        )
        if not isinstance(config.routing, ngc.Pinned):
            arities = {}
            for pair in pairs:
                arities.setdefault((len(pair[0]), len(pair[1])), pair)
            pairs = tuple(arities.values())
        if isinstance(query.forwarding, Mesh):
            # Setup is validated on a concrete set. A combined claim does not
            # ask Core for a tunnel set with several terminal nodes.
            pairs = tuple(
                ((source,), (tail,))
                for sources, targets in pairs
                for source in sources
                for tail in targets
            )
        evaluate(graph, config, pairs, options, 1)


def evaluate(
    topology,
    config: ngc.FlowPolicyConfig,
    native_pairs,
    options,
    workers: int,
    *,
    per_pair_eligibility=None,
):
    """Evaluate each pair once with the native evaluator the question names."""
    if isinstance(config.routing, ngc.Pinned):
        # Supplied programs have fixed endpoints and no native pair batch.
        if not native_pairs:
            validate_model(topology, config, options)
            return ()
        return schedule_cases(
            native_pairs,
            lambda pair: native_forwarding(
                ngc.evaluate_demand, topology.graph, pair[0], pair[1], options
            ),
            workers,
        )
    if len(native_pairs) == 1:
        return tuple(
            native_forwarding(
                ngc.evaluate_demand, topology.graph, sources, destinations, options
            )
            for sources, destinations in native_pairs
        )
    # An empty batch still applies the native graph-dependent model checks.
    return native_forwarding(
        ngc.evaluate_pairs,
        topology.graph,
        native_pairs,
        options,
        per_pair_eligibility=per_pair_eligibility,
        workers=workers,
    )


def bind_capacity(
    topology,
    query: CapacityQuery,
    endpoints,
    positions,
    pool_id=None,
    *,
    prefix: InputPath = ("query",),
) -> ngc.FlowPolicyConfig:
    declaration = query.forwarding
    path = (*prefix, "forwarding")
    named = named_routes(topology, declaration, path)
    pair = endpoints[0] if endpoints else Endpoints((), ())
    if (
        isinstance(declaration.routing, (PinnedRoutes, PinnedDAG))
        and len(endpoints) != 1
    ):
        raise InputError(path, "a pinned model requires one endpoint pair", declaration)
    try:
        if isinstance(declaration.routing, (PinnedRoutes, PinnedDAG)) or (
            isinstance(declaration.routing, CentralizedTE)
            and declaration.routing.support is not None
        ):
            from ngraph.analysis.programs import validate_written_restrictions

            flows = tuple(query.pairs)
            for index in positions:
                flow = flows[index]
                validate_written_restrictions(
                    topology,
                    declaration,
                    named,
                    topology._barred_nodes(
                        topology.native_nodes(flow.sources),
                        topology.native_nodes(flow.destinations),
                    ),
                )
        config = materialize_config(topology, named, pair, declaration, pool_id)
        # A combined counted pair is materialized with one synthetic head.
        heads = (
            1
            if pool_id is not None
            else max((len(endpoints[i].sources) for i in positions), default=0)
        )
        check_config(config, heads)
        return config
    except InputError as error:
        raise materialization_failure(error, path) from error


def _case_pairs(
    topology,
    config,
    pairs,
    mask,
    job,
    template,
    workers,
    *,
    barred,
    transit,
    row_masks,
    keep_first_hops=False,
):
    """Evaluate native batches, or bind each marked SPF destination's own table."""
    graph = topology.graph
    marks = mark_mask(graph, mask, job.marks)
    shortest = isinstance(config.routing, ngc.ShortestPaths)
    prefixes = hop_prefixes(config.routing, job.prefixes)
    first_hops = (
        keep_first_hops
        and shortest
        and template.offer is None
        and config.admission == ngc.Admission.LOSSY
    )

    def options(config, eligibility):
        return ngc.EvaluationOptions(
            config,
            eligibility=eligibility,
            outputs=template.outputs,
            offer=template.offer,
            design_demand=template.design_demand,
        )

    ordinary = not job.mark_nodes and (not shortest or (marks is None and not prefixes))
    if not pairs or (
        not first_hops
        and not job.mark_nodes
        and (not shortest or (marks is None and not prefixes))
    ):
        active = config if marks is None else te_config(config, marks)
        single = row_masks.get(barred[0], mask) if len(barred) == 1 else mask
        opts = options(active, single)
        if transit and len(barred) > 1:
            values = evaluate(
                topology,
                active,
                pairs,
                opts,
                workers,
                per_pair_eligibility=tuple(transit.get(nodes) for nodes in barred),
            )
        else:
            values = evaluate(topology, active, pairs, opts, workers)
        return (
            (topology, row_masks.get(nodes, mask), active, result, None, None)
            for nodes, result in zip(barred, values, strict=True)
        )

    available = graph.edge_capacity_units()
    searches = (
        {
            (targets, nodes): ShortestRoutes(
                graph,
                row_masks.get(nodes, mask),
                marks,
                targets,
                prefixes,
                job.mark_nodes,
            )
            for targets, nodes in dict.fromkeys(
                (targets, nodes)
                for (_, targets), nodes in zip(pairs, barred, strict=True)
            )
        }
        if shortest and not ordinary
        else {}
    )

    def one(item):
        (sources, targets), nodes = item
        allowed = row_masks.get(nodes, mask)
        if not shortest:
            targets, active = te_destinations(
                topology, config, targets, allowed, job.marks, job.mark_nodes, marks
            )
            result = native_forwarding(
                ngc.evaluate_demand, graph, sources, targets, options(active, allowed)
            )
            return topology, allowed, active, result, None, None
        if ordinary:
            from ngraph.analysis.first_hops import FirstHops

            result, installed = FirstHops.compute(
                graph, sources, targets, options(config, allowed)
            )
            return topology, allowed, config, result, None, installed
        search = searches[targets, nodes]
        active, eligible, costs, selected = search.bind(
            config, allowed, sources, available
        )
        current, physical = topology, allowed
        if (
            isinstance(active.routing, ngc.Pinned)
            and template.offer is None
            and config.admission == ngc.Admission.LOSSY
        ):
            current, physical, eligible = search.first_hop_topology(
                topology, allowed, selected
            )
            routing = config.routing
            assert isinstance(routing, ngc.ShortestPaths)
            weights = routing.edge_weights
            if weights is not None:
                routing = ngc.ShortestPaths(
                    allocation=routing.allocation,
                    source_allocation=routing.source_allocation,
                    weight_basis=routing.weight_basis,
                    edge_weights=tuple(
                        weights[topology._edge_id_by_ref[e]] for e in current.edge_refs
                    ),
                    tie_break=routing.tie_break,
                    multipath=routing.multipath,
                    parallel_edges=routing.parallel_edges,
                )
            active = ngc.FlowPolicyConfig(routing=routing, admission=config.admission)
        opts = options(active, eligible)
        installed = None
        if first_hops:
            from ngraph.analysis.first_hops import FirstHops

            result, installed = FirstHops.compute(current.graph, sources, targets, opts)
        else:
            result = native_forwarding(
                ngc.evaluate_demand, current.graph, sources, targets, opts
            )
        return current, physical, config, result, costs, installed

    return schedule_cases(tuple(zip(pairs, barred, strict=True)), one, workers)


def _check_capacity_amounts(query, q, path):
    check_amounts(q, question_inputs(query, path))


def _terminal_pools(query, pairs):
    if isinstance(query.forwarding, Mesh) or not isinstance(
        query.forwarding.routing, CentralizedTE
    ):
        return ()
    return tuple(targets for _, targets in pairs if len(targets) > 1)


def _collect_capacity(
    prepared: Prepared,
    query: CapacityQuery,
    *,
    cases,
    workers,
    selected,
    costs=False,
    details=False,
    keep_failures=False,
    keep_first_hops=False,
) -> _CapacityCapture:
    """Answer independent capacity pairs on their own graphs at the prepared q."""
    from dataclasses import replace

    topology = prepared._physical
    pools_at_q = _capacity_ranges(topology, query, ("query",))
    offer = _effective_offer(query, ("query",))
    endpoints, groups = _capacity_work(prepared, query, ("query",), pools_at_q)
    cost_report = marginal = None
    query_pairs = tuple(query.pairs)
    if costs:
        from ngraph.analysis.costs import cost_distribution, uses_marginal_curve

        cost_report, marginal = cost_distribution, uses_marginal_curve
    routing = query.forwarding.routing
    cases = resolve_cases(
        topology,
        cases,
        pinned_residuals=(
            ("pair-000000", cast(Sequence[Sequence[int]], routing.residual)),
        )
        if isinstance(routing, (PinnedDAG, PinnedRoutes))
        and routing.residual is not None
        else (),
        include_masked_changes=any(pool is not None for _, pool, _, _ in groups),
        case_graphs=tuple(
            (base, _terminal_pools(query, pairs)) for base, _, _, pairs in groups
        ),
    )
    by_case: list[dict[int, _CapacityRow | _SelfPair]] = [
        {
            i: _SelfPair(f"pair-{i:06d}", pair.sources[0])
            for i, pair in enumerate(endpoints)
            if pair.sources == pair.destinations
        }
        for _ in cases
    ]
    failures = {}
    for base, pool, positions, pairs in groups:
        owner = None if pool is None else (pool.head.owner, pool._tail)
        config = bind_capacity(base, query, endpoints, positions, owner)
        barred = tuple(
            base._barred_nodes(
                base.native_nodes(query_pairs[i].sources),
                base.native_nodes(query_pairs[i].destinations),
            )
            for i in positions
        )
        shortest = isinstance(config.routing, ngc.ShortestPaths)
        outputs = required_outputs(
            selected,
            by_source=details or (cost_report is not None and shortest),
            program=cost_report is not None
            and not shortest
            and marginal is not None
            and not marginal(config.routing),
            residual=selected.saturated_boundary_edges,
        )
        template = evaluation_options(
            base, config, offer, query.design_demand, None, outputs
        )
        if (name := named_table(query.forwarding)) is not None:
            assert isinstance(query.forwarding, ForwardingModel)
            routing = config.routing
            assert isinstance(routing, ngc.ShortestPaths)
            table = WeightTable(dict(query.forwarding.weights[name]))
            path = ("query", "forwarding", "weights", name)
            check_next_hops(
                base,
                cases,
                (
                    WeightedFlow(path, table, routing, pair[0], pair[1], nodes, ())
                    for pair, nodes in zip(pairs, barred, strict=True)
                ),
            )
        terminal_pools = _terminal_pools(query, pairs)
        for current, jobs in case_groups(base, cases, terminal_pools):
            bound = (
                config
                if current is base
                else bind_capacity(current, query, endpoints, positions, owner)
            )
            transit = {
                nodes: current.graph.eligibility(excluded_nodes=nodes)
                for nodes in set(barred)
                if nodes
            }
            for case_index, job in jobs:
                if case_index in failures:
                    continue
                mask = _intersect_exclusions(current, job.nodes, job.edges)
                row_masks = {
                    nodes: ngc.Eligibility.intersect(mask, exclusion)
                    for nodes, exclusion in transit.items()
                }
                try:
                    if (
                        isinstance(query.forwarding, Mesh)
                        and len(pairs) == 1
                        and len(pairs[0][1]) > 1
                    ):
                        from ngraph.analysis.capacity_mesh import combined_mesh

                        (index,) = positions
                        by_case[case_index][index] = combined_mesh(
                            current,
                            query_pairs[index],
                            query.forwarding,
                            endpoints[index],
                            index,
                            ngc.EvaluationOptions(
                                bound,
                                eligibility=row_masks.get(barred[0], mask),
                                outputs=outputs,
                                offer=template.offer,
                                design_demand=template.design_demand,
                            ),
                            pool,
                            case_mask=mask,
                            marks=mark_mask(current.graph, mask, job.marks),
                            marked_nodes=job.mark_nodes,
                        )
                        continue
                    evaluated = _case_pairs(
                        current,
                        bound,
                        pairs,
                        mask,
                        job,
                        template,
                        workers,
                        barred=barred,
                        transit=transit,
                        row_masks=row_masks,
                        keep_first_hops=keep_first_hops,
                    )
                except _LossIteration as error:
                    if not keep_failures:
                        assert error.__cause__ is not None
                        raise error.__cause__ from None
                    failures[case_index] = error.failure
                    by_case[case_index].clear()
                    continue
                shortest_costs = {}
                allowed = {}
                for index, nodes, (
                    variant,
                    physical,
                    active,
                    result,
                    path_costs,
                    first_hops,
                ) in zip(positions, barred, evaluated, strict=True):
                    residual_key = nodes, variant.graph.uid()
                    if selected.residual and residual_key not in allowed:
                        allowed[residual_key] = physical.edge_allowed().copy()
                    pair = endpoints[index]
                    distribution, unavailable = None, MappingProxyType({})
                    targets = tuple(
                        current.node_id_by_name[node] for node in pair.destinations
                    )
                    terminal_cost = (
                        bool(current._egress_edges)
                        and len(targets) > 1
                        and not set(job.mark_nodes).isdisjoint(targets)
                    )
                    if cost_report is not None:
                        key = (targets, nodes)
                        if (
                            shortest
                            and path_costs is None
                            and key not in shortest_costs
                        ):
                            search = ngc.spf(
                                current.graph,
                                targets,
                                ngc.SpfOptions(
                                    ngc.Direction.REVERSE, eligibility=physical
                                ),
                            )
                            shortest_costs[key] = search.costs
                        distribution, unavailable = cost_report(
                            variant,
                            active,
                            result,
                            targets,
                            physical,
                            pool=pool,
                            program=result.program,
                            shortest_costs=shortest_costs.get(key)
                            if path_costs is None
                            else path_costs,
                            terminal_cost=terminal_cost,
                        )
                    result = physical_result(
                        variant,
                        result,
                        physical,
                        variant.native_nodes(query_pairs[index].sources),
                        selected,
                        pooled=pool is not None,
                        terminal_cost=terminal_cost,
                    )
                    by_case[case_index][index] = _CapacityRow(
                        f"pair-{index:06d}",
                        pair,
                        result,
                        pool,
                        distribution,
                        unavailable,
                        variant
                        if keep_first_hops
                        or pool is not None
                        or job.metrics
                        or current._egress_edges
                        or variant is not current
                        else None,
                        first_hops,
                        _allowed=allowed.get(residual_key),
                    )
                    del variant, physical
                del mask, evaluated, row_masks
            del transit
    completed: tuple[CaseResult[_CapacityRow | _SelfPair], ...] = tuple(
        CaseResult(
            job.record,
            MappingProxyType(
                {
                    "converged": CaseState(
                        tuple(rows[i] for i in range(len(endpoints)))
                        if index not in failures
                        else (),
                        None,
                        failures.get(index),
                    )
                }
            ),
        )
        for index, (job, rows) in enumerate(zip(cases, by_case, strict=True))
    )
    # A single pooled pair has the same edge coordinates in each case.
    result_topology = groups[0][0] if len(groups) == 1 else topology
    context = (
        prepared
        if result_topology is prepared._topology
        else replace(prepared, _topology=result_topology)
    )
    return _CapacityCapture(
        context,
        AnalysisMetadata(workers),
        OutputSelection(selected, costs, details),
        completed,
        query,
    )
