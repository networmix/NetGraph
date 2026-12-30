"""Translate NetLab-Model requests to prepared NetGraph analyses."""

from collections.abc import Mapping as _Mapping
from collections.abc import Sequence as _Sequence
from dataclasses import replace as _replace
from functools import partial as _partial
from itertools import product as _product
from typing import Any as _Any
from typing import cast as _cast
from typing import overload as _overload

import numpy as _np
from netlab_model import CaseEvidence as _CaseEvidence
from netlab_model import DemandSplit as _DemandSplit
from netlab_model import DemandTree as _DemandTree
from netlab_model import DemandUnplaced as _DemandUnplaced
from netlab_model import ForwardingModel as _ForwardingInput
from netlab_model import InstalledBefore as _InstalledBefore
from netlab_model import NumericColumn as _NumericColumn
from netlab_model import Place as _Place
from netlab_model import RecordValue as _RecordValue
from netlab_model import Refusal as _Refusal
from netlab_model import Refused as _Refused
from netlab_model import Request as _Request
from netlab_model import Result as _Result
from netlab_model import ResultStudy as _ResultStudy
from netlab_model import TopologyEdge as _TopologyEdge

from ngraph._errors import InputError as _InputError
from ngraph._errors import InputTypeError as _InputTypeError
from ngraph._errors import (
    _ForwardingRestrictionRefusal,
    _MissingWeightRefusal,
    _NoReadingRefusal,
    _OutputRefusal,
    _PlacementCostRefusal,
    _PlacementDelayRefusal,
    _SubQuantumCapacityError,
)
from ngraph.analysis.capacity import CapacityQuery as _CapacityQuery
from ngraph.analysis.capacity import max_flows as _max_flows
from ngraph.analysis.cases import Case as _Case
from ngraph.analysis.flow_results import _DEFAULT_OUTPUTS, Outputs
from ngraph.analysis.max_scale import MaxScaleQuery as _MaxScaleQuery
from ngraph.analysis.max_scale import _run_searches
from ngraph.analysis.placement import PlacementQuery as _PlacementQuery
from ngraph.analysis.preparation import _prepare_columns as _bind_columns
from ngraph.analysis.topology import _ColumnInput
from ngraph.analysis.units import UnitsSettings as _UnitsSettings
from ngraph.frontend import _load_selection
from ngraph.frontend._bgp import Bgp
from ngraph.frontend._capacity_refusal import (
    case_location,
    case_refusal,
    missing_weight_refusal,
)
from ngraph.frontend._capacity_refusal import (
    written_capacity_refusal as _written_capacity_refusal,
)
from ngraph.frontend._evidence import capacity_row, search_evidence, static_evidence
from ngraph.frontend._outputs import (
    _capacity_readings,
    _Edges,
    _elements,
    _native_node_rows,
)
from ngraph.frontend._placement_cases import placement_result
from ngraph.frontend._placement_reader import (
    ScopeLoads,
    _accounting,
    _conditions,
    scale_outputs,
)
from ngraph.frontend._table_replay import forwarding_place
from ngraph.frontend._table_replay import replay as _evaluate_recorded
from ngraph.model._typed_network import DirectedLink as _DirectedLink
from ngraph.model._typed_network import Network as _TypedNetwork
from ngraph.model._typed_network import RoutingDomain as _RoutingDomain
from ngraph.model._typed_network import _read_only
from ngraph.model.demand import (
    CentralizedTE as _CentralizedTE,
)
from ngraph.model.demand import (
    ControllerGroup as _ControllerGroup,
)
from ngraph.model.demand import (
    Demand as _Demand,
)
from ngraph.model.demand import (
    DemandPolicy as _DemandPolicy,
)
from ngraph.model.demand import (
    DistributedTE as _DistributedTE,
)
from ngraph.model.demand import (
    Flow as _Flow,
)
from ngraph.model.demand import (
    ForwardingGroup as _ForwardingGroup,
)
from ngraph.model.demand import (
    ForwardingModel as _ForwardingModel,
)
from ngraph.model.demand import (
    Mesh as _Mesh,
)
from ngraph.model.demand import (
    PinnedRoutes as _PinnedRoutes,
)
from ngraph.model.demand import (
    RouteSpec as _RouteSpec,
)
from ngraph.model.demand import (
    ShortestPaths as _ShortestPaths,
)
from ngraph.model.demand import (
    Split as _Split,
)
from ngraph.model.demand import (
    Unplaced as _Unplaced,
)
from ngraph.model.demand import (
    WCMPController as _WCMPController,
)
from ngraph.utils.values import flag as _flag
from ngraph.utils.values import integer as _integer


def _columns(
    request: _Request,
    names: dict[int, str],
    *,
    delay: bool,
    edges: _Mapping[tuple[int, int], _TopologyEdge] | None = None,
) -> _ColumnInput:
    """Hand the model's leaves and link members to the engine in model row order.

    ``edges`` replaces the written metrics and capacities, by link and sending
    node. A link without an edge keeps its row, for the caller to exclude.
    """
    cols = request.network
    ordered_nodes = list(names)
    positions = {row: i for i, row in enumerate(ordered_nodes)}
    count = len(cols.link_rows)

    def directional(columns, convert):
        a, b = columns.from_a, columns.from_b
        if a is b:
            return [convert(a.value_at(i)) for i in range(count)]
        return [(convert(a.value_at(i)), convert(b.value_at(i))) for i in range(count)]

    if edges is None:
        amounts = directional(cols.capacity, lambda amount: amount)
        metrics = directional(cols.metric, int)
    else:

        def seen(read):
            values = {key: read(edge) for key, edge in edges.items()}
            return [
                (values.get((link, a), 1), values.get((link, b), 1))
                for link, a, b in zip(
                    cols.link_rows.tolist(),
                    cols.a.tolist(),
                    cols.b.tolist(),
                    strict=True,
                )
            ]

        amounts = seen(lambda edge: edge.capacity)
        metrics = seen(lambda edge: edge.metric)
    delays = None
    if delay:
        with request.answering():
            delays = directional(cols.require_delay(), lambda amount: amount)
    domains = request.model.domains
    domain_names = tuple(
        domains.addresses[domain.row] for domain in cols.routing_domains if domain.nodes
    )
    try:
        network = _TypedNetwork(
            [names[row] for row in ordered_nodes],
            _np.asarray([positions[a] for a in cols.a.tolist()], dtype=_np.int64),
            _np.asarray([positions[b] for b in cols.b.tolist()], dtype=_np.int64),
            amounts,
            metrics,
            link_delay=delays,
            node_local_repair=tuple(
                cols.node_local_repair[row] for row in ordered_nodes
            )
            if cols.node_local_repair
            else None,
            node_switchover=tuple(cols.node_switchover[row] for row in ordered_nodes)
            if cols.node_switchover
            else None,
            routing_domains=tuple(
                _RoutingDomain(
                    tuple(positions[row] for row in domain.nodes), domain.transit
                )
                for domain in cols.routing_domains
                if domain.nodes
            ),
        )
    except _InputError as error:
        path = error.path
        if (
            len(path) >= 2
            and isinstance(path[0], str)
            and path[0].startswith("link_")
            and isinstance(path[1], int)
        ):
            row = int(cols.link_rows[path[1]])
            field = path[0].removeprefix("link_")
            raise _network_link_refusal(request, error, row, field) from error
        raise _engine_refusal(
            error, _question_place(request), request.question
        ) from error
    return _ColumnInput(
        network,
        tuple(request.model.links.identity(int(row)) for row in cols.link_rows),
        routing_domain_labels=domain_names,
    )


def _demand_tree(
    tree: _DemandTree,
    indices: dict[int, int],
) -> _Flow | _Split | _Unplaced:
    if isinstance(tree, _DemandSplit):
        return _Split(tuple(_demand_tree(child, indices) for child in tree.children))
    if isinstance(tree, _DemandUnplaced):
        return _Unplaced(tree.reason)
    return _Flow(
        tuple(sorted(indices[row] for row in tree.sources)),
        tuple(sorted(indices[row] for row in tree.targets)),
    )


def _plain(value: _RecordValue) -> _Any:
    if isinstance(value, _Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    return value


def _engine_refusal(
    error: _InputError,
    site: _Place,
    element: str,
) -> _Refused:
    message = f"{error.reason}, got {error._got}"
    rule = (
        "rule-refused"
        if isinstance(error, _ForwardingRestrictionRefusal)
        else "engine-refused"
    )
    return _Refused((_Refusal(rule, message, (site,), (element,)),))


def _network_link_refusal(request: _Request, error: _InputError, row: int, field: str):
    table = request.model.links
    column = table.get_effective(field)
    authored = table.get_column(field) if column is None else column.value
    mark = -1 if authored is None else int(authored.place[row])
    site = request.model.place(mark) if mark >= 0 else _question_place(request)
    return _engine_refusal(error, site, table.identity(row))


def _question_place(request: _Request) -> _Place:
    table = request.model.questions
    row = table.row(request.question)
    place = _cast(_NumericColumn, table.column("place")).ints[row]
    return request.model.place(int(place))


def _forwarding(
    value: _ForwardingInput,
    nodes: dict[int, int],
    links: dict[int, int],
    owner: str,
    domain: str | None,
    *,
    laid: bool,
) -> _DemandPolicy:
    """Lower one resolved, authored scope without reparsing its grammar.

    A question that is not `laid` computes the paths for each demand it tries.
    """

    def directed(ref):
        return _DirectedLink(links[ref.link], nodes[ref.from_])

    def build(path, constructor, *args, **kwargs):
        try:
            return constructor(*args, **kwargs)
        except _InputError as error:
            tail = error.path
            if tail[:1] == ("routing",):
                tail = tail[1:]
            raise _engine_refusal(error, value.place((*path, *tail)), owner) from error

    options = {k: _plain(v) for k, v in value.options.items()}
    planning = {
        key: options.pop(key)
        for key in ("traffic_matrix", "headroom")
        if key in options
    }
    if not laid:
        planning = {}
    supports = {
        name: tuple(map(directed, spec.edges)) for name, spec in value.supports.items()
    }
    if value.routing == "centralized_te":
        routing = build((), _CentralizedTE, **options)
    elif value.routing == "distributed_te":
        routing = build((), _DistributedTE, **options)
    elif value.routing == "bgp":
        # Bind the physical underlay. The solver of the domain gives every route.
        routing = _ShortestPaths()
    elif value.routing in {"shortest_paths", "open_r"}:
        # Model supplies the symmetric costs of a settled Open/R network.
        routing = build((), _ShortestPaths, **options)
    elif value.routing == "pinned":
        routing = build((), _PinnedRoutes, tuple(value.routes), **options)
    else:
        control = value.wcmp_controller
        assert value.routing == "wcmp_controller" and control is not None

        def group(item, path):
            return build(
                path,
                _ControllerGroup,
                item.share,
                None if item.edge is None else directed(item.edge),
                tuple(
                    group(child, (*path, "children", i))
                    for i, child in enumerate(item.children)
                ),
            )

        groups = tuple(
            _ForwardingGroup(
                nodes[tree.router],
                tuple(
                    group(item, ("forwarding_groups", name, "groups", i))
                    for i, item in enumerate(tree.groups)
                ),
                name,
            )
            for name, tree in value.forwarding_groups.items()
        )
        routing = build(
            (),
            _WCMPController,
            control.scope,
            tuple(nodes[row] for row in control.igp_domain),
            tuple(nodes[row] for row in control.bgp_edge),
            groups,
        )
    if value.mesh is not None:
        assert value.count is not None and domain is not None
        return build(
            (),
            _Mesh,
            f"{domain}/{value.mesh}",
            value.count,
            routing,
            up_to=value.up_to,
            admission=value.admission,
            supports=supports,
            **planning,
        )
    routes = {
        name: build(
            ("routes", name),
            _RouteSpec,
            nodes=None
            if route.nodes is None
            else tuple(nodes[node] for node in route.nodes),
            links=None
            if route.links is None
            else tuple(links[link] for link in route.links),
            support=route.support,
            head=None if route.head is None else nodes[route.head],
            weight=route.weight,
        )
        for name, route in value.routes.items()
    }
    weights = {
        name: tuple((directed(edge), weight) for edge, weight in spec.entries)
        for name, spec in value.weights.items()
    }
    return build(
        (),
        _ForwardingModel,
        routing,
        value.admission,
        domain,
        routes,
        supports,
        weights,
        **planning,
    )


def _query(
    request: _Request,
    indices: dict[int, int],
):
    name = request.question
    if request.type == "placement":
        return _PlacementQuery(demands=name, scale=request.scale)

    if request.type == "max_scale":
        return _MaxScaleQuery(demands=name)

    flow = request.flows
    assert flow is not None
    if flow.pairs is not None:
        pairs = tuple(
            _Flow(
                tuple(indices[row] for row in source),
                tuple(indices[row] for row in target),
            )
            for source, target in flow.pairs
        )
    else:
        # Model gives node rows in address order.
        sources, targets = (
            tuple(indices[int(row)] for row in end)
            for end in (flow.source, flow.destination)
        )
        pairs = (
            (_Flow(sources, targets),)
            if flow.mode == "combine"
            else tuple(
                _Flow((source,), (target,))
                for source, target in _product(sources, targets)
            )
        )
    return _CapacityQuery(pairs)


def _check_request(request: _Request) -> None:
    if not isinstance(request, _Request):
        raise _InputTypeError(("request",), "expected a NetLab-Model Request", request)


def _prepare(request: _Request, *, delay_distribution: bool = False):
    cols = request.network
    names = dict(
        zip(cols.leaves.tolist(), request.model.nodes.address(cols.leaves), strict=True)
    )
    name = request.question
    demand_columns = request.demands
    exclusions = demand_columns.exclude
    demand_names = request.demand_names
    columns = _columns(
        request, names, delay=delay_distribution or bool(request.delay_bounds)
    )
    try:
        settings = _UnitsSettings(
            resolution=cols.units.resolution, precision=cols.units.precision
        )
        if request.replays:
            amounts = tuple(
                rate * scale * request.scale
                for rate, scale in zip(
                    demand_columns.rate.values(), demand_columns.scale, strict=True
                )
            )
            return _bind_columns(
                columns,
                settings,
                {},
                (),
                replay_amounts=amounts,
                replay_leaves=len(request.leaves),
            ), None
        index_by_name = {
            node: i for i, node in enumerate(columns.network.node_names.tolist())
        }
        indices = {row: index_by_name[node] for row, node in names.items()}
        wires = {int(row): i for i, row in enumerate(cols.link_rows.tolist())}
        policies = {}
        demands = []
        for address, rate, priority, scale, tree, selected, exclude in zip(
            demand_names,
            demand_columns.rate.values(),
            demand_columns.priority.values(),
            demand_columns.scale,
            request.demand_trees,
            demand_columns.forwarding,
            exclusions,
            strict=True,
        ):
            model = request.forwarding_models[selected]
            if selected not in policies:
                domain = (
                    None
                    if model.domain is None
                    else request.model.domains.address((model.domain,))[0]
                )
                policies[selected] = _forwarding(
                    model,
                    indices,
                    wires,
                    address,
                    domain,
                    laid=request.type == "placement",
                )
            demands.append(
                _Demand(
                    address,
                    rate * scale,
                    _demand_tree(tree, indices),
                    policies[selected],
                    0 if priority is None else int(priority),
                    exclude=_elements(exclude, indices, wires),
                )
            )
        query = _query(request, indices)
        prepared = _bind_columns(
            columns,
            settings,
            {name: demands}
            if isinstance(query, (_PlacementQuery, _MaxScaleQuery))
            else {},
            (query,),
            question=name,
            offers={name: tuple(zip(*request.offer_range(), strict=True))}
            if request.type == "placement" and demand_columns.drawn_scales
            else {},
        )
        if request.bgp is not None:
            solver = Bgp(request, prepared.rosters[name])
            prepared = _replace(prepared, _case_solver=solver)
        return prepared, query
    except _SubQuantumCapacityError as error:
        raise _written_capacity_refusal(request, error) from error
    except _InputError as error:
        path = error.path
        if (
            path[:2] in {("network", "link_capacity"), ("network", "link_metric")}
            and len(path) >= 3
        ):
            row = int(cols.link_rows[_cast(int, path[2])])
            raise _network_link_refusal(
                request, error, row, _cast(str, path[1]).removeprefix("link_")
            ) from error
        rate_index = None
        if path[:3] == ("request", "demands", "rate") and len(path) == 4:
            rate_index = path[3]
        elif path[:2] == ("demands", name) and len(path) == 4 and path[3] == "rate":
            rate_index = path[2]
        if isinstance(rate_index, int):
            i = rate_index
            site = request.model.place(int(demand_columns.rate.place[i]))
            raise _engine_refusal(error, site, demand_names[i]) from error
        raise _placement_failure_error(request, error) from error


def _placement_failure_error(request: _Request, error: _InputError) -> _Refused:
    refusal = _authored_placement_refusal(request, error)
    if isinstance(
        error, (_MissingWeightRefusal, _PlacementCostRefusal, _PlacementDelayRefusal)
    ):
        if error.study is not None and error.case is not None:
            return case_refusal(
                request,
                error.study,
                error.case,
                refusal,
                located=not isinstance(error, _MissingWeightRefusal),
            )
    if error._case_position is None:
        return refusal
    study, case = error._case_position
    assert study is not None
    return case_refusal(request, study, case, refusal)


def _authored_placement_refusal(request: _Request, error: _InputError) -> _Refused:
    path = error.path
    declaration = request.forwarding
    owner = request.question
    if (
        path[:2] == ("demands", owner)
        and len(path) >= 4
        and isinstance(path[2], int)
        and path[3] in ("forwarding", "priority")
    ):
        index = path[2]
        owner = request.model.demands.address((request.demands.rows[index],))[0]
        declaration = request.forwarding_models[request.demands.forwarding[index]]
        tail = path[4:]
    elif path[:2] == ("query", "forwarding"):
        tail = path[2:]
    elif path[:1] == ("demands",) and path[-1:] == ("destinations",) and len(path) >= 3:
        # Mesh leaf errors name the demand itself, not the roster. Search only
        # the selected rows, without turning a failed lookup into a new refusal.
        matches = request.demand_names
        if path[1] in matches:
            row = int(request.demands.rows[matches.index(path[1])])
            mark = _cast(_NumericColumn, request.model.demands.column("place")).ints[
                row
            ]
            return _Refused(
                (
                    _Refusal(
                        "engine-refused",
                        error.reason,
                        (request.model.place(int(mark)),),
                        (_cast(str, path[1]),),
                    ),
                )
            )
        tail = ()
    else:
        tail = ()
    if isinstance(declaration, _ForwardingInput):
        if tail[:1] in (("routing",), ("controller",)):
            tail = tail[1:] or tail
        if tail[:1] == ("forwarding_groups",) and len(tail) > 1:
            group = tail[1]
            if isinstance(group, int):
                if group < len(declaration.forwarding_groups):
                    group = tuple(declaration.forwarding_groups)[group]
            tail = (tail[0], group, *tail[2:])
        if isinstance(error, _ForwardingRestrictionRefusal) and tail[:1] == ("routes",):
            tail = ("routes", str(error.value))
        if isinstance(error, _MissingWeightRefusal):
            return missing_weight_refusal(request, error, declaration.place(tail))
        return _engine_refusal(
            error,
            declaration.place(tail),
            owner,
        )
    return _engine_refusal(error, _question_place(request), request.question)


def _capacity_result(request, bound, query, outputs, workers, *, evidence=False):
    edges = _Edges(bound, request)
    nodes = _native_node_rows(request)
    addresses = request.model.nodes.addresses
    names = bound._physical._public_names

    def endpoint(end):
        return tuple(addresses[i] for i in sorted(nodes[names[j]] for j in end))

    pairs = tuple(
        (endpoint(pair.sources), endpoint(pair.destinations)) for pair in query.pairs
    )
    counts = []
    flows = request.flows
    assert flows is not None
    exclude = _elements(flows.exclude, *edges.case_rows)
    reference = _Case(nodes=exclude.nodes, links=exclude.links, edges=exclude.edges)
    for study_index, study in enumerate(request.studies):
        conditions = tuple(
            _conditions(request, bound, study_index, study, reference=reference)
        )
        answers = _max_flows(
            bound,
            query,
            tuple(plan for plan, _, _ in conditions),
            outputs,
            workers,
            tuple(
                delivery.case if delivery.dropped else None
                for _, delivery, _ in conditions
            ),
        )
        # The paths are computed before any traffic meets a drop.
        failures = {
            i: _replace(failure, in_source=conditions[i][1].dropped)
            for i, (_, failure) in enumerate(answers)
            if failure is not None
        }
        case_rows = tuple(rows for rows, _ in answers)
        flow = _np.zeros((len(answers), len(pairs)), dtype=_np.int64)
        directional = (
            _np.zeros((*flow.shape, 2, len(edges.link_rows)), dtype=_np.int64)
            if outputs.edge_flows
            else None
        )
        for i, rows in enumerate(case_rows):
            for j, row in enumerate(rows):
                if row is None:
                    continue
                flow[i, j] = row.result.delivered
                if directional is not None:
                    directional[i, j] = edges.on(row.topology).directions(
                        row.result.edge_flows
                    )
        empty = _read_only(_np.zeros((len(answers), 0), dtype=_np.int64))
        counts.append(
            _ResultStudy(
                study.name,
                tuple("failed" if i in failures else "ok" for i in range(len(answers))),
                empty,
                empty,
                empty,
                empty,
                empty,
                None if directional is None else _read_only(directional[..., 0, :]),
                None if directional is None else _read_only(directional[..., 1, :]),
                (),
                (),
                (),
                (),
                pairs=pairs,
                flow=_read_only(flow),
                case_outputs=_capacity_readings(
                    edges, case_rows, outputs, len(pairs), failures
                ),
                kind=study.kind,
                state=study.state,
                leaves=(),
                leaf_amounts={},
                evidence=tuple(
                    None
                    if i in failures
                    else _CaseEvidence(
                        rows=tuple(capacity_row(edges, row, outputs) for row in rows)
                    )
                    for i, rows in enumerate(case_rows)
                )
                if evidence
                else None,
            )
        )
    return _Result(request.token, bound.q, tuple(counts))


def _max_scale_result(request, bound, query, outputs, workers, *, evidence=False):
    native = []
    studies = []
    edges = _Edges(bound, request)
    assert request.scale_resolution is not None
    accounting = _accounting(request, bound.rosters[request.question].accounting)
    for study_index, study in enumerate(request.studies):
        conditions = tuple(_conditions(request, bound, study_index, study))
        try:
            values = _run_searches(
                query,
                bound,
                tuple(case for case, _, _ in conditions),
                request.scale_resolution,
                request.scale_up_to,
                outputs,
                workers,
                case_label=_partial(case_location, request, study_index),
                down_nodes=tuple(down for _, _, down in conditions),
                deliveries=tuple(
                    delivery.case if delivery.dropped else None
                    for _, delivery, _ in conditions
                ),
            )
        except (
            _MissingWeightRefusal,
            _PlacementCostRefusal,
            _PlacementDelayRefusal,
        ) as error:
            raise error.located(study=study_index) from error
        except _InputError as error:
            if error._case_position is not None:
                error._case_position = study_index, error._case_position[1]
            elif (
                len(error.path) >= 2
                and error.path[0] == "cases"
                and isinstance(error.path[1], int)
            ):
                error._case_position = study_index, error.path[1]
            raise
        native.extend(values)
        failures = {
            i: value.failure
            for i, value in enumerate(values)
            if value.failure is not None
        }
        empty = _read_only(_np.zeros((len(values), 0), dtype=_np.int64))
        loads = ScopeLoads(request, len(values)) if outputs.loads else None
        if loads is not None:
            for i, value in enumerate(values):
                if value.best is not None:
                    loads.add(i, value.best, 0)
        studies.append(
            _ResultStudy(
                study.name,
                tuple("failed" if i in failures else "ok" for i in range(len(values))),
                empty,
                empty,
                empty,
                empty,
                empty,
                None,
                None,
                *accounting,
                kind=study.kind,
                scale=tuple(value.scale for value in values),
                case_outputs=scale_outputs(request, bound, values, outputs, failures),
                leaves=(),
                leaf_amounts={},
                state=study.state,
                evidence=tuple(
                    None
                    if value.failure is not None
                    else search_evidence(edges, value, outputs, detailed=evidence)
                    for value in values
                ),
                **({} if loads is None else loads.fields()),
            )
        )
    return _Result(request.token, bound.q, tuple(studies), native=tuple(native))


def _recorded_answer(request: _Request, outputs: Outputs) -> _Result[_ResultStudy]:
    try:
        if outputs.cost_distribution:
            raise _InputError(
                ("outputs", "cost_distribution"),
                "recorded-table replay does not expose final path attribution",
                True,
            )
        bound, _ = _prepare(request, delay_distribution=outputs.delay_distribution)
        return _evaluate_recorded(
            request, bound.units_report, delay_distribution=outputs.delay_distribution
        )
    except _InputError as error:
        field = "from" if isinstance(request.forwarding, _InstalledBefore) else "table"
        refusal = _engine_refusal(
            error, forwarding_place(request, field), request.question
        )
        if isinstance(error, _PlacementDelayRefusal) and error.study is not None:
            refusal = case_refusal(
                request, error.study, error.case, refusal, located=True
            )
        raise refusal from error


def _check_outputs(request: _Request, outputs: Outputs, evidence: bool) -> None:
    """Refuse, before any calculation, a reading that the answer has no place for."""
    refused: dict[str, tuple[str, str | None]] = {}
    if request.replays:
        # The replay locates its refusal of cost_distribution at the question.
        kept = "edge_flows", "loads", "delay_distribution", "cost_distribution"
        refused = {
            name: ("for a recorded table", None)
            for name in outputs.__dataclass_fields__
            if name not in kept
        }
    elif request.bgp is not None:
        for name in ("forwarding", "delay_distribution", "cost_distribution"):
            refused[name] = "for recursive BGP forwarding", None
    elif request.type == "max_flow":
        if outputs.loads:
            raise _NoReadingRefusal("loads", "a max_flow question", "edge_flows")
        refused["forwarding"] = "for a maximum flow, which installs none", None
        if not evidence:
            for name in ("calls", "cost"):
                refused[name] = "for a maximum flow without evidence", None
    elif evidence:
        refused["forwarding"] = "as a document reading", None
    for name, (reason, instead) in refused.items():
        if getattr(outputs, name):
            raise _OutputRefusal(name, reason, instead)


@_overload
def run(
    request: _Request,
    *,
    workers: int | None = None,
    outputs: Outputs = _DEFAULT_OUTPUTS,
    evidence: bool = False,
    load_selection: None = None,
) -> _Result[_ResultStudy]: ...


@_overload
def run(
    request: _Request,
    *,
    workers: int | None = None,
    outputs: Outputs = _DEFAULT_OUTPUTS,
    evidence: bool = False,
    load_selection: tuple[_Sequence[int], _Sequence[int], _Sequence[int]],
) -> _load_selection.SelectedResult: ...


def run(
    request: _Request,
    *,
    workers: int | None = None,
    outputs: Outputs = _DEFAULT_OUTPUTS,
    evidence: bool = False,
    load_selection: tuple[_Sequence[int], _Sequence[int], _Sequence[int]] | None = None,
) -> _Result[_ResultStudy]:
    """Compute a request from `netlab_model.ask` for `netlab_model.attach`.

    `workers` limits the number of threads that compute cases in parallel.
    `None` sets the limit to the CPU count. Within this budget a controller
    failure batch uses at most eight threads. When all priorities use short
    native calls per demand, one thread computes the cases to avoid repeated
    handoffs of the Python interpreter lock. `outputs` selects extra readings. With
    `evidence=True` the result keeps the data that
    `netlab_model.project_answers` needs to write an answers document, which
    cannot contain installed forwarding.

    For a computed placement, `load_selection=(required, groups, candidates)`
    selects loads in study and case order. Give boolean or 0/1 flags and group
    numbers from 0 to 2**63 - 1. The result's `selected_loads` maps case numbers in each
    study to arrays by scope, link and direction. It includes successful
    required cases and every candidate tied at its group's largest positive loss.
    Requesting all loads with `outputs.loads` keeps those too. Use
    `frontend.LoadSelection` to name these three inputs. The return type is
    `frontend.SelectedResult`. Outside the controller batch, NetGraph computes
    loads for every case and selects readings as each batch of results becomes
    available. A large batch can need memory for many more cases than you keep.

    **Raises**

    - `ngraph.InputError` if an argument is invalid. With `evidence=True`, an
      unsupported publication option also raises this error at `outputs`.
    - `netlab_model.Refused` if the model or the question cannot be computed,
      including unsupported readings reported against the question. Its
      `refusals` name the places in the model.
    """
    _check_request(request)
    selection = _load_selection.checked(request, load_selection)
    if not isinstance(outputs, Outputs):
        raise _InputTypeError(("outputs",), "expected Outputs", outputs)
    evidence = _flag(evidence, ("evidence",))
    if workers is not None:
        workers = _integer(workers, ("workers",), minimum=1)
    if request.type not in ("placement", "max_flow", "max_scale"):
        raise _InputError(("request", "type"), "unknown question type", request.type)
    if outputs.reference_cost and (request.type != "placement" or request.replays):
        raise _InputError(
            ("outputs", "reference_cost"),
            "least healthy path cost requires a computed placement",
            True,
        )
    try:
        _check_outputs(request, outputs, evidence)
    except _OutputRefusal as error:
        if evidence or request.replays:
            raise
        # A caller that runs many questions goes on with the others.
        place = _question_place(request)
        raise _Refused(
            (_Refusal("engine-refused", error.text(), (place,), (request.question,)),)
        ) from error
    if request.replays:
        # A recorded-table refusal keeps its question, from preparation on;
        # gate evidence reads it.
        with request.answering():
            return _recorded_answer(request, outputs)
    worker_count = "auto" if workers is None else workers
    try:
        if outputs.delay_distribution and request.type != "placement":
            raise _InputError(
                ("outputs", "delay_distribution"),
                "delivered path delay requires a placement question",
                True,
            )
        bound, query = _prepare(request, delay_distribution=outputs.delay_distribution)
        retained = _replace(outputs, cost=True) if evidence else outputs
        if isinstance(query, _PlacementQuery):
            result = placement_result(
                request,
                bound,
                query,
                retained,
                worker_count,
                evidence=evidence,
                selection=selection,
            )
        elif isinstance(query, _MaxScaleQuery):
            result = _max_scale_result(
                request,
                bound,
                query,
                retained,
                worker_count,
                evidence=evidence,
            )
        else:
            result = _capacity_result(
                request, bound, query, retained, worker_count, evidence=evidence
            )
        return (
            _replace(
                result,
                evidence=static_evidence(_Edges(bound, request), bound, retained),
            )
            if evidence
            else result
        )
    except _InputError as error:
        if len(error.path) >= 3 and error.path[:2] in (
            ("network", "node_local_repair"),
            ("network", "node_switchover"),
        ):
            names = request.model.nodes.addresses
            name = names[int(request.network.leaves[_cast(int, error.path[2])])]
            raise _Refused(
                (
                    _Refusal(
                        "missing-fact",
                        error.reason,
                        (_question_place(request),),
                        (name,),
                    ),
                )
            ) from error
        raise _placement_failure_error(request, error) from error
