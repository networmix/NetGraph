"""Bind one typed physical network, its rosters and its planned questions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from types import MappingProxyType
from typing import Callable

import netgraph_core as ngc

from ngraph._errors import InputError, InputPath, InputTypeError
from ngraph.analysis.capacity import (
    CapacityQuery,
    _capacity_pool_plans,
    _validate_capacity,
)
from ngraph.analysis.demands import (
    bind_plans,
    leaves,
    pair_endpoints,
    pooled,
    roster_ingresses,
    typed_plans,
)
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.topology import (
    Prepared,
    _check_augmented_range,
    _check_graph_range,
    _compile_columns,
    _Ingress,
    _ingress_capacities,
    _link_units,
    _outgoing,
)
from ngraph.analysis.units import (
    UnitsSettings,
    amount_units_at,
    choose_resolution,
    demand_amounts,
    make_report,
    question_inputs,
    split_count,
)
from ngraph.model.demand import (
    Demand,
    DemandPolicy,
    Mesh,
    ShortestPaths,
)
from ngraph.results import PreparationScope, approximations
from ngraph.utils.values import Number, as_fraction, collection, text


def _declared_counts(declaration, heads):
    """Classify a declaration without materializing graph-bound routes or weights."""
    if isinstance(declaration, Mesh):
        return 0, heads * declaration.count
    model = declaration.routing
    if isinstance(model, ngc.ShortestPaths):
        return int(
            model.allocation == ngc.RouteAllocation.EQUAL
            and model.source_allocation in (None, ngc.SourceAllocation.EQUAL)
            and declaration.admission == ngc.Admission.LOSSLESS
        ), 0
    return int(
        isinstance(model, ShortestPaths)
        and model.allocation == "equal"
        and model.source_allocation in (None, "equal")
        and declaration.admission == "controlled"
    ), 0


@dataclass(frozen=True)
class _GraphPlan:
    ingresses: Callable[[float], tuple[_Ingress, ...]]
    path: InputPath
    value: object = None


def _demand_rows(name, entries):
    path = ("demands", name)
    rows = collection(entries, path)
    for i, row in enumerate(rows):
        if not isinstance(row, Demand):
            raise InputTypeError((*path, i), "expected Demand", row)
        if not isinstance(row.forwarding, DemandPolicy):
            raise InputTypeError(
                (*path, i, "forwarding"),
                "write a ForwardingModel or a Mesh",
                row.forwarding,
            )
    return rows


def _prepare_columns(
    columns,
    settings,
    demands,
    queries,
    *,
    question=None,
    replay_amounts=(),
    replay_leaves=0,
    offers: Mapping[str, Sequence[Sequence[Number]]] = MappingProxyType({}),
):
    """Bind the network and rosters at one quantum.

    `offers` gives a roster's smallest and largest offers when cases have their own,
    in declaration order, so that the quantum suits every case.
    """
    if not isinstance(settings, UnitsSettings):
        raise InputTypeError(("units",), "expected UnitsSettings", settings)
    if not isinstance(demands, Mapping):
        raise InputTypeError(
            ("demands",), "expected a mapping of roster names", demands
        )
    if not isinstance(queries, Sequence) or isinstance(queries, (str, bytes)):
        raise InputTypeError(("queries",), "expected a sequence of queries", queries)
    for index, query in enumerate(queries):
        if not isinstance(query, (CapacityQuery, PlacementQuery, MaxScaleQuery)):
            raise InputTypeError(("queries", index), "expected a query", query)
    network = columns.network
    names = tuple(network.node_names.tolist())
    nodes_count = len(names)
    node_ids = {name: i for i, name in enumerate(names)}
    demand_rows = {
        text(name, ("demands",)): _demand_rows(name, values)
        for name, values in demands.items()
    }
    inputs, coefficients = {}, {}
    for i, amount in enumerate(network.link_capacity):
        if network._capacity_pairs[i]:
            for side in range(2):
                path = network._capacity_path(i, side)
                inputs[path] = "capacity", amount[side], path
                coefficients[path] = 1
        else:
            path = network._capacity_path(i, 0)
            inputs[path] = "capacity", amount[0], path
            coefficients[path] = 2

    for i, amount in enumerate(replay_amounts):
        path = ("request", "demands", "rate", i)
        inputs[path] = "demand", amount, path

    for name, rows in demand_rows.items():
        for atom in demand_amounts(rows, ("demands", name)):
            inputs[atom[2]] = atom
        for ordinal, demand in enumerate(rows):
            at = ("demands", name, ordinal, "forwarding", "headroom")
            if demand.forwarding.headroom > 1:
                amount = as_fraction(demand.rate) * as_fraction(
                    demand.forwarding.headroom
                )
                inputs[at] = "demand", amount, at
        for bound, amounts in enumerate(offers.get(name, ())):
            for ordinal, amount in enumerate(amounts):
                at = ("demands", name, ordinal, "rate")
                inputs[(*at, bound)] = "demand", amount, at
    for index, query in enumerate(queries):
        path = ("queries", index)
        if isinstance(query, CapacityQuery):
            for atom in question_inputs(query, path):
                inputs[atom[2]] = atom
        elif isinstance(query, PlacementQuery) and query.scale != 1:
            at = (*path, "scale")
            for ordinal, demand in enumerate(demand_rows.get(query.demands, ())):
                inputs[(*at, ordinal)] = (
                    "demand",
                    as_fraction(demand.rate) * as_fraction(query.scale),
                    at,
                )

    # The question owns its explicit amounts, then come the network columns
    # and nominal rosters. Both fixed and automatic q use that same order.
    order = {"queries": 0, "network": 1, "demands": 2, "request": 2}
    inputs = dict(sorted(inputs.items(), key=lambda entry: order[entry[1][2][0]]))
    fixed_amounts = (
        None
        if settings.resolution == "auto"
        else amount_units_at(settings.resolution, inputs)
    )

    # Static split counts and pooled shapes need valid endpoints. Hold a
    # binding refusal until the supplied amounts have passed their q checks.
    plans_by_name = {}
    deferred: list[InputError] = []
    for name, rows in demand_rows.items():
        plans_by_name[name] = typed_plans(names, name, rows, deferred=deferred)
    graphs = []
    nominal = {}
    roster_groups = set(plans_by_name) if question is None else set()
    for name, plans in plans_by_name.items():
        path = ("demands", name)

        def at_one(q, plans=plans):
            return roster_ingresses(plans, node_ids, q)

        graph = _GraphPlan(at_one, path)
        graphs.append(graph)
        nominal[name] = graph
        if name in offers:

            def at_largest(q, plans=plans, rates=offers[name][1]):
                return roster_ingresses(plans, node_ids, q, rates=rates)

            graphs.append(_GraphPlan(at_largest, path))
    groups, selected, bindings = [], [], []
    for index, query in enumerate(queries):
        path = ("queries", index)
        selected.append(index)
        if isinstance(query, (PlacementQuery, MaxScaleQuery)):
            name = query.demands
            if not isinstance(name, str):
                raise InputTypeError(
                    (*path, "demands"), "planned queries must name a roster", name
                )
            if name not in plans_by_name:
                bindings.append(
                    (path, InputError((*path, "demands"), "unknown roster", name))
                )
                continue
            plans = plans_by_name[name]
            roster_groups.add(name)
            if isinstance(query, PlacementQuery):
                at = (*path, "scale")

                def for_scale(q, plans=plans, scale=query.scale, at=at):
                    return roster_ingresses(
                        plans,
                        node_ids,
                        q,
                        scale=scale,
                        path=at,
                    )

                graphs.append(_GraphPlan(for_scale, at, query.scale))
            continue
        bindings.append((path, query))
        declaration = query.forwarding
        k, tunnels = _declared_counts(declaration, 1)
        for pair in query.pairs:
            if pair.sources == pair.destinations:
                continue
            shared = pooled(pair.sources, query.forwarding)
            heads = 1 if shared else len(pair.sources)
            if question is None or tunnels:
                groups.append((path, k, heads * tunnels))
        for _, at, value, for_pair in _capacity_pool_plans(query, path, nodes_count):
            graphs.append(_GraphPlan(for_pair, at, value))

    split_groups = [(("request", "demands"), replay_leaves, 0)] if replay_leaves else []
    for name, values in plans_by_name.items():
        if name in roster_groups:
            equal = tunnels = 0
            for plan in values:
                for leaf in leaves(plan.root):
                    if leaf.endpoints is None:
                        continue
                    heads = 1 if leaf._pooled else len(leaf.endpoints.sources)
                    k, t = _declared_counts(plan.forwarding, heads)
                    equal += k
                    tunnels += t
            split_groups.append((("demands", name), equal, tunnels))

    costs = sum(network.link_metric.ravel().tolist())

    @cache
    def plans_at(q):
        return tuple((plan, plan.ingresses(q)) for plan in graphs)

    def graph_range(q, physical):
        _check_graph_range(q, physical, costs, ("network", "link_capacity"))
        biggest_capacity, biggest_cost = physical, costs
        outgoing = None
        for plan, ingresses in plans_at(q):
            if not ingresses:
                continue
            if outgoing is None:
                outgoing = _outgoing(network, _link_units(network, q))
            ingress = _ingress_capacities(outgoing, ingresses)
            total, cost = _check_augmented_range(
                q, physical, costs, ingress, plan.path, plan.value
            )
            biggest_capacity = max(biggest_capacity, total)
            biggest_cost = max(biggest_cost, cost)
        return biggest_capacity, biggest_cost

    nodes, directed_links = len(names), 2 * len(network.link_source)
    group_count = split_count(nodes, directed_links, (*split_groups, *groups))
    q, limited_by, range_limit, bounds, sums = choose_resolution(
        settings,
        inputs,
        coefficients,
        group_count[3],
        graph_range,
        fixed_amounts=fixed_amounts,
    )
    if deferred:
        raise deferred[0]
    capacities = []
    for path, candidate in bindings:
        if isinstance(candidate, InputError):
            raise candidate
        pair_endpoints(candidate.pairs, names, path)
        capacities.append((path, candidate))
    physical = _compile_columns(columns, q)
    compiled = {(): physical}
    for _, ingresses in plans_at(q):
        if ingresses not in compiled:
            compiled[ingresses] = _compile_columns(columns, q, ingresses)
    resolved = {
        name: bind_plans(compiled[nominal[name].ingresses(q)], name, values)
        for name, values in plans_by_name.items()
    }
    report = make_report(
        q,
        settings,
        PreparationScope(tuple(selected), tuple(resolved)),
        bounds,
        nodes,
        directed_links,
        group_count,
        limited_by,
        range_limit,
        *sums,
    ).with_approximations(
        tuple(entry for roster in resolved.values() for entry in approximations(roster))
    )
    topology = (
        next(iter(resolved.values()))._topology if len(resolved) == 1 else physical
    )
    assert topology is not None
    prepared = Prepared(
        network,
        topology,
        MappingProxyType(resolved),
        report,
        columns,
        physical,
        MappingProxyType(compiled),
    )
    for path, query in capacities:
        _validate_capacity(prepared, query, path)
    return prepared
