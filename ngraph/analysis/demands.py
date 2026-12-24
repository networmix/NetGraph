"""Canonical physical selections and total-preserving demand expansion."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from threading import Lock
from types import MappingProxyType
from typing import TYPE_CHECKING

import netgraph_core as ngc

from ngraph._errors import InputError, InputPath, InputTypeError
from ngraph.analysis.cases import _checked_elements, element_ids
from ngraph.analysis.topology import (
    NamedRoutes,
    _case_topology,
    _check_prepared,
    _Ingress,
    _ingress_capacities,
    _outgoing,
    _PoolKey,
    _Topology,
    case_capacity_units,
)
from ngraph.analysis.units import required_units, split_units
from ngraph.analysis.validation import validate_model
from ngraph.model._typed_network import SyntheticIngress
from ngraph.model.demand import (
    CentralizedTE,
    Demand,
    DemandPolicy,
    DistributedTE,
    Flow,
    ForwardingModel,
    Mesh,
    PinnedDAG,
    PinnedRoutes,
    ShortestPaths,
    Split,
    Unplaced,
    WCMPController,
    native_admission,
)
from ngraph.results import (
    DiscardedShare,
    Endpoints,
    ExpansionAccounting,
    ExpansionLeaf,
    ExpansionParent,
    ExpansionSplit,
    Leaf,
    PoolHead,
    PoolMetadata,
    ResolvedDemand,
    Roster,
)
from ngraph.utils.values import Number, as_fraction, collection, text

if TYPE_CHECKING:
    from ngraph.analysis.preparation import Prepared


@dataclass(frozen=True)
class _Expansion:
    spec: Demand
    base_id: str
    declaration_ordinal: int
    root: ExpansionSplit | ExpansionLeaf

    @property
    def rate(self) -> Number:
        return self.spec.rate

    @property
    def forwarding(self) -> DemandPolicy:
        return self.spec.forwarding


def own_pairs(pairs: Iterable[Flow]) -> tuple[Flow, ...]:
    values = collection(pairs, ("pairs",))
    for i, value in enumerate(values):
        if not isinstance(value, Flow):
            raise InputTypeError(("pairs", i), "expected Flow", value)
    return values


def pair_endpoints(
    pairs: Iterable[Flow], names: Sequence[str], path: InputPath
) -> tuple[Endpoints, ...]:
    return tuple(
        _endpoints(flow, names, (*path, "pairs", i)) for i, flow in enumerate(pairs)
    )


def _endpoints(flow: Flow, names: Sequence[str], path: InputPath) -> Endpoints:
    for end, indices in (
        ("sources", flow.sources),
        ("destinations", flow.destinations),
    ):
        for j, index in enumerate(indices):
            if index >= len(names):
                raise InputError(
                    (*path, end, j), "node index outside the network", index
                )
    return Endpoints(
        tuple(names[index] for index in flow.sources),
        tuple(names[index] for index in flow.destinations),
    )


def typed_plans(
    names: Sequence[str],
    name: str,
    demands: Sequence[Demand],
    *,
    deferred: list[InputError] | None = None,
) -> tuple[_Expansion, ...]:
    """Draft the expansion, optionally retaining binding faults for after ranges."""

    def bind_failure(error: InputError) -> None:
        if deferred is None:
            raise error
        deferred.append(error)

    plans = []
    seen = set()
    meshes = {}
    mesh_heads = {}
    for ordinal, demand in enumerate(collection(demands, ("demands", name))):
        if not isinstance(demand, Demand):
            raise InputTypeError(("demands", name, ordinal), "expected Demand", demand)
        if demand.id in seen:
            bind_failure(
                InputError(
                    ("demands", name, ordinal, "id"), "duplicate demand id", demand.id
                )
            )
            continue
        seen.add(demand.id)
        fwd = demand.forwarding
        path = ("demands", name, ordinal)
        if not isinstance(fwd, DemandPolicy):
            raise InputTypeError(
                (*path, "forwarding"), "write a ForwardingModel or a Mesh", fwd
            )
        if isinstance(fwd, Mesh):
            previous = meshes.setdefault(fwd.name, demand)
            if previous.forwarding != fwd:
                bind_failure(
                    InputError(
                        (*path, "forwarding"), f"two meshes named {fwd.name}", fwd
                    )
                )
                continue
            if previous.priority != demand.priority:
                bind_failure(
                    InputError(
                        (*path, "priority"),
                        f"mesh {fwd.name} carries priorities {previous.priority} and {demand.priority} ({previous.id} and {demand.id})",
                        demand.priority,
                    )
                )
                continue
        order = 0
        label = f"demands.{name}[{ordinal}]({demand.id})"

        def resolve(
            node: Flow | Split | Unplaced,
            path: InputPath,
            *,
            label=label,
            demand=demand,
            forwarding_path=("demands", name, ordinal, "forwarding"),
        ):
            nonlocal order
            if isinstance(node, Split):
                return ExpansionSplit(
                    label,
                    tuple(
                        resolve(child, (*path, "children", i))
                        for i, child in enumerate(node.children)
                    ),
                )
            leaf_id = f"{demand.id}|{order}"
            index = order
            order += 1
            if isinstance(node, Unplaced):
                return ExpansionLeaf(leaf_id, index, None, node.reason)
            try:
                if node.sources == node.destinations:
                    raise InputError(
                        path, "a demand leaf must have disjoint endpoints", node
                    )
                endpoints = _endpoints(node, names, path)
                routing = demand.forwarding.routing
                if (
                    isinstance(demand.forwarding, Mesh)
                    and isinstance(routing, CentralizedTE)
                    and routing.source_allocation == "optimized"
                ):
                    source_set = frozenset(endpoints.sources)
                    keys = tuple(
                        (demand.forwarding.name, head, tail)
                        for head in endpoints.sources
                        for tail in endpoints.destinations
                    )
                    for mesh, head, tail in keys:
                        prior, first = mesh_heads.get(
                            (mesh, head, tail), (source_set, leaf_id)
                        )
                        if prior != source_set:
                            raise InputError(
                                forwarding_path,
                                f"head {head} to {tail} belongs to two source sets of mesh {mesh}: {first} and {leaf_id}",
                                demand.forwarding,
                            )
                    for key in keys:
                        mesh_heads.setdefault(key, (source_set, leaf_id))
            except InputError as error:
                if deferred is None:
                    raise
                deferred.append(error)
                # Retain this branch's nominal share, but it has no graph
                # attachment. It cannot reach the solver with an error pending.
                return ExpansionLeaf(leaf_id, index, None, "invalid endpoints")
            return ExpansionLeaf(
                leaf_id,
                index,
                endpoints,
                None,
                pooled(node.sources, demand.forwarding),
            )

        root = resolve(demand.flows, ("demands", name, ordinal, "flows"))
        plans.append(_Expansion(demand, demand.id, ordinal, root))
    return tuple(plans)


def leaves(root: ExpansionSplit | ExpansionLeaf) -> tuple[ExpansionLeaf, ...]:
    if isinstance(root, ExpansionLeaf):
        return (root,)
    return tuple(leaf for child in root.children for leaf in leaves(child))


def pooled(sources: Sequence[int], declaration: DemandPolicy) -> bool:
    """Whether a counted, optimized policy shares its ingress head."""
    return (
        len(sources) > 1
        and isinstance(declaration, Mesh)
        and isinstance(declaration.routing, CentralizedTE)
        and declaration.routing.source_allocation == "optimized"
    )


def mesh_pairs(
    leaf: Leaf, topology: _Topology
) -> tuple[tuple[tuple[str, tuple[int, ...], int], ...], ...]:
    """Return a leaf's mesh pair keys, grouped by the heads that split its offer."""
    mesh = leaf.forwarding
    if not isinstance(mesh, Mesh):
        return ()
    sources = leaf.flow.sources
    if pooled(sources, mesh):
        # A pool key uses the canonical set of public indices, not head order.
        heads = (tuple(sorted(sources)),)
    else:
        heads = tuple(
            (head,) for head in sorted(sources, key=topology._native_nodes.__getitem__)
        )
    return tuple(
        tuple((mesh.name, group, tail) for tail in leaf.flow.destinations)
        for group in heads
    )


def _branches(root, path=()):
    if isinstance(root, ExpansionLeaf):
        yield path, root
    else:
        for i, child in enumerate(root.children):
            yield from _branches(child, (*path, i))


def _roster_rows(plans):
    """Resolved rows, in priority, declaration and tree order."""
    for plan in sorted(plans, key=lambda value: value.spec.priority):
        for branch, leaf in _branches(plan.root):
            if leaf.endpoints is not None:
                yield plan, branch, leaf


def _leaf_expansions(rows: Iterable[Leaf]) -> Iterator[int]:
    """Number each demand's resolved leaves in tree order, skipping unplaced leaves."""
    next_expansion: dict[str, int] = {}
    for row in rows:
        index = next_expansion.get(row.demand, 0)
        next_expansion[row.demand] = index + 1
        yield index


def roster_ingresses(plans, nodes, q, *, scale: Number = 1, path=None, rates=None):
    """Find the shared ingress heads. `rates` replaces the plans' own rates in plan order."""
    if rates is None:
        rates = tuple(plan.rate for plan in plans)
    if not any(pooled((0, 1), plan.forwarding) for plan in plans):
        if path is not None:
            for rate in rates:
                required_units(rate, q, path, scale=scale)
        return ()
    offers = {}
    for plan, rate in zip(plans, rates, strict=True):
        lossy = plan.forwarding.admission == "none"
        if path is not None or (
            lossy and any(leaf._pooled for leaf in leaves(plan.root))
        ):
            amount_path = path or ("demand", plan.base_id, "rate")
            total = required_units(rate, q, amount_path, scale=scale)
            if lossy:
                offers.update(
                    (leaf.id, units)
                    for leaf, units in expand_units(plan.root, total)
                    if leaf._pooled
                )
    rows = tuple(_roster_rows(plans))
    pairs: dict[tuple[str, tuple[int, ...], int], _Ingress] = {}
    for row, (plan, _, leaf) in enumerate(rows):
        if not leaf._pooled:
            continue
        assert leaf.endpoints is not None
        sources = tuple(sorted(nodes[src] for src in leaf.endpoints.sources))
        tails = sorted(nodes[tail] for tail in leaf.endpoints.destinations)
        for tail in tails:
            key = plan.forwarding.name, sources, tail
            assert isinstance(key[0], str)
            amount = offers.get(leaf.id)
            if key in pairs:
                pool = pairs[key]
                if amount is not None:
                    pairs[key] = replace(pool, offer=(pool.offer or 0) + amount)
            else:
                pairs[key] = _Ingress(row, sources, amount, key)
    count = Counter(pool.owner for pool in pairs.values())
    return tuple(
        replace(pool, tail=key[2]) if count[pool.owner] > 1 else pool
        for key, pool in pairs.items()
    )


def roster_topology(prepared, roster, scale) -> _Topology:
    path = ("query", "scale")
    assert roster._topology is not None
    if not roster._topology._ingresses:
        return roster._topology
    ingresses = roster_ingresses(
        roster._plans,
        prepared._physical._public_id_by_name,
        prepared._physical.q,
        scale=scale,
    )
    if ingresses == roster._topology._ingresses:
        return roster._topology
    return prepared._graph_for(ingresses, path, scale)


class _SearchRosters:
    """Reuse graph and roster bindings while the offer changes."""

    def __init__(self, prepared: Prepared, roster: Roster):
        base = roster._topology
        assert base is not None
        self.prepared, self.roster, self.base = prepared, roster, base
        self._lock = Lock()
        self._outgoing = ()
        self._pools = {}
        self._cases = {}
        self._rosters = {base.graph.uid(): roster}
        if base._ingresses:
            physical = prepared._physical
            caps = physical.graph.edge_capacity_units()[physical.link_edges]
            self._outgoing = tuple(_outgoing(prepared.network, caps))
            self._pools[self._signature(base._ingresses)] = base

    def _signature(self, ingresses):
        # The physical arcs and costs are fixed for this search. Only the
        # identities and effective capacities of the attached arcs can change.
        return (
            tuple((pool.key, pool.sources, pool.pair) for pool in ingresses),
            tuple(_ingress_capacities(self._outgoing, ingresses)),
        )

    def at_scale(self, scale, rates=None):
        """The roster for `scale` times its rates, or times the given rates in plan order."""
        if not self.base._ingresses:
            return self.roster
        ingresses = roster_ingresses(
            self.roster._plans,
            self.prepared._physical._public_id_by_name,
            self.prepared.q,
            scale=scale,
            rates=rates,
        )
        key = self._signature(ingresses)
        with self._lock:
            chosen = self._pools.get(key)
            if chosen is None:
                chosen = self.prepared._graph_for(ingresses, ("query", "scale"), scale)
                self._pools[key] = chosen
        # A later case reduction can expose a smaller floor on an ingress.
        # Keep the actual offer for that reduction, even on a reused graph.
        if chosen._ingresses != ingresses:
            chosen = replace(chosen, _ingresses=ingresses)
        return self.bind(chosen)

    def case(self, base, changes, metrics, *, egresses=()):
        private = ()
        if changes and base._ingresses:
            capacities = case_capacity_units(base, changes)
            private = tuple(int(capacities[i]) for i in base._private_edges)
        key = (base.graph.uid(), changes, metrics, egresses, private)
        with self._lock:
            chosen = self._cases.get(key)
            if chosen is None:
                chosen = _case_topology(base, changes, metrics, egresses=egresses)
                self._cases[key] = chosen
        if chosen._ingresses != base._ingresses:
            chosen = replace(chosen, _ingresses=base._ingresses)
        return chosen

    def bind(self, topology):
        key = topology.graph.uid()
        with self._lock:
            roster = self._rosters.get(key)
            if roster is None:
                roster = rebind_roster(self.prepared, topology, self.roster)
                self._rosters[key] = roster
        return (
            roster
            if roster._topology is topology
            else replace(roster, _topology=topology)
        )


_NO_ROUTES = NamedRoutes()


def named_routes(topology, declaration, path):
    """Compile names only when the declaration contains or uses them."""
    model = declaration.routing
    if (
        declaration.supports
        or isinstance(declaration, ForwardingModel)
        and (declaration.routes or declaration.weights)
        or isinstance(model, (PinnedRoutes, PinnedDAG))
        or isinstance(model, ShortestPaths)
        and model.edge_weights is not None
        or isinstance(model, CentralizedTE)
        and model.support is not None
    ):
        from ngraph.analysis.programs import compile_forwarding

        return compile_forwarding(topology, declaration, path)
    return _NO_ROUTES


def materialization_failure(exc: InputError, path: InputPath) -> InputError:
    from ngraph.analysis.programs import forwarding_failure

    return forwarding_failure(exc, path)


def materialize_config(
    topology: _Topology,
    named: NamedRoutes,
    endpoints: Endpoints,
    policy: DemandPolicy,
    pool_id: _PoolKey | None = None,
) -> ngc.FlowPolicyConfig:
    model = policy.routing
    # Paths for a forecast are computed as a controlled placement of it. The
    # written admission applies to the traffic that later arrives on them.
    admission = native_admission(
        "controlled" if policy.traffic_matrix == "forecast" else policy.admission
    )
    if isinstance(model, (PinnedRoutes, PinnedDAG)):
        from ngraph.analysis.programs import pinned_config

        return pinned_config(topology, endpoints, model, named, admission)
    if isinstance(model, ShortestPaths):
        routing = model._native(
            None if model.edge_weights is None else named.vector(model.edge_weights)
        )
    elif isinstance(model, DistributedTE):
        assert isinstance(policy, Mesh)
        ceiling = (
            ngc.AbsoluteCost(model.max_metric)
            if model.max_metric is not None
            else ngc.CostStretch(model.max_stretch)
            if model.max_stretch is not None
            else None
        )
        routing = ngc.DistributedTE(
            ngc.TunnelCount(policy.count),
            cost_ceiling=ceiling,
            min_unreserved_bandwidth=required_units(
                model.min_unreserved_bandwidth,
                topology.q,
                ("routing", "min_unreserved_bandwidth"),
            ),
            tie_break=ngc.RouteTieBreak.__members__[model.tie_break.upper()],
            parallel_edges=model.parallel_edges,
        )
    else:
        assert isinstance(model, CentralizedTE)
        support = None if model.support is None else named.supports[model.support]
        if support is not None and pool_id is not None:
            from ngraph.analysis.programs import dag_from_edges

            support = dag_from_edges(
                topology.graph,
                (
                    *map(int, support.via_edges()),
                    *(
                        i
                        for i, ref in enumerate(topology.edge_refs)
                        if isinstance(ref, SyntheticIngress)
                        and (ref.owner, ref.tail) == pool_id
                    ),
                ),
            )
        weights = None
        if model.source_weights is not None:
            weights = [0] * topology.graph.num_nodes()
            for node, value in model.source_weights.items():
                if node >= len(topology.node_names):
                    raise InputError(
                        ("routing", "source_weights", node),
                        "unknown physical node",
                        node,
                    )
                weights[topology._native_nodes[node]] = value
        routing = ngc.CentralizedTE(
            source_allocation=ngc.SourceAllocation.__members__[
                model.source_allocation.upper()
            ],
            source_weights=weights,
            support=support,
            tunnel_count=ngc.TunnelCount(policy.count, up_to=policy.up_to)
            if isinstance(policy, Mesh)
            else None,
            prefer_headroom=model.prefer_headroom,
        )
    return ngc.FlowPolicyConfig(routing=routing, admission=admission)


def expand_units(
    root: ExpansionSplit | ExpansionLeaf, total: int
) -> tuple[tuple[ExpansionLeaf, int], ...]:
    if isinstance(root, ExpansionLeaf):
        return ((root, total),)
    shares = split_units(total, len(root.children))
    return tuple(
        item
        for child, share in zip(root.children, shares, strict=True)
        for item in expand_units(child, share)
    )


def scaled_expansion(
    demands: Roster,
    scale: Number,
    q: Number,
    rates: Sequence[Number] | None = None,
) -> tuple[Mapping[str, int], tuple[ExpansionAccounting, ...]]:
    """Rescale physical parents; retain exact discard accounting and zero leaves.

    `rates` replaces the parents' own rates in declaration order.
    """
    amounts, accounting = {}, []
    parents = demands._expansion_template
    if rates is None:
        rates = tuple(parent.physical_volume for parent in parents)
    for parent, rate in zip(parents, rates, strict=True):
        declared = required_units(
            rate, q, ("demand", parent.base_id, "rate"), scale=scale
        )
        discards = []
        branches = None
        resolved = 0
        for leaf, amount in expand_units(parent.root, declared):
            if leaf.discard_reason is None:
                amounts[leaf.id] = amount
                resolved += amount
            else:
                if branches is None:
                    branches = {
                        child.id: branch for branch, child in _branches(parent.root)
                    }
                discards.append(
                    DiscardedShare(branches[leaf.id], amount, leaf.discard_reason)
                )
        accounting.append(
            ExpansionAccounting(
                parent.base_id, declared, resolved, declared - resolved, tuple(discards)
            )
        )
    return MappingProxyType(amounts), tuple(accounting)


def leaf_amounts(root, volume: Number) -> dict[str, Fraction]:
    """Each leaf's exact physical share of its declaration, before any rounding."""
    amounts: dict[str, Fraction] = {}

    def visit(node, amount):
        if isinstance(node, ExpansionLeaf):
            amounts[node.id] = amount
            return
        for child in node.children:
            visit(child, amount / len(node.children))

    visit(root, as_fraction(volume))
    return amounts


def _plan_label(plan, name):
    return f"demands.{name}[{plan.declaration_ordinal}]({plan.base_id})"


def roster_reference(value: str, path: InputPath) -> str:
    """Check that the query names a roster."""
    if isinstance(value, Roster):
        raise InputTypeError(path, "write the roster name, not a Roster", value.name)
    return text(value, path)


def query_roster(prepared: Prepared, name: str) -> Roster:
    _check_prepared(prepared)
    try:
        return prepared.rosters[name]
    except KeyError:
        raise InputError(("query", "demands"), "unknown roster", name) from None


def rebind_roster(prepared, topology, roster):
    """Reuse physical expansion plans to bind a roster on a capacity variant."""
    return bind_plans(topology, roster.name, roster._plans)


def controller_refusal(roster: Roster, error: InputError) -> InputError:
    """Locate a case-table refusal in the forwarding that declared its groups."""
    owner = next(
        plan
        for plan in roster._plans
        if isinstance(plan.forwarding.routing, WCMPController)
    )
    return materialization_failure(
        error, ("demands", roster.name, owner.declaration_ordinal, "forwarding")
    )


def bind_plans(
    topology: _Topology,
    name: str,
    plans: Sequence[_Expansion],
) -> Roster:
    """Bind the physical leaves and compute shared controller tables."""
    controller = None
    declared_controller = None
    controller_path = None
    consumers = []
    exclusions = []
    for plan in plans:
        routing = plan.forwarding.routing
        path = ("demands", name, plan.declaration_ordinal, "exclude")
        exclude = plan.spec.exclude
        _checked_elements(exclude, path, subject="an exclusion")
        excluded = element_ids(topology, exclude, path)
        exclusions.append(excluded)
        if not isinstance(routing, WCMPController):
            continue
        if any(excluded):
            raise InputError(
                path, "WCMPController does not support demand exclusions", exclude
            )
        path = ("demands", name, plan.declaration_ordinal, "forwarding")
        if declared_controller is None:
            from ngraph.analysis.controller import compile_setup

            declared_controller = routing
            controller_path = path
            try:
                controller = compile_setup(topology, routing)
            except InputError as error:
                raise materialization_failure(error, path) from error
        elif routing != declared_controller:
            raise InputError(
                (*path, "routing"),
                "all WCMPController demands in one roster must use the same controller",
                routing,
            )
        consumers.extend(
            (plan, leaf) for leaf in leaves(plan.root) if leaf.endpoints is not None
        )
    tables, reports = (), None
    if consumers:
        assert controller is not None
        for plan, leaf in consumers:
            try:
                controller.check_leaf(
                    topology,
                    leaf.endpoints,
                    _plan_label(plan, name),
                    plan.forwarding.name,
                )
            except InputError as exc:
                path = ("demands", name, plan.declaration_ordinal, "forwarding")
                raise materialization_failure(exc, path) from exc
        amounts = {
            plan.base_id: leaf_amounts(plan.root, plan.rate)
            for plan in plans
            if isinstance(plan.forwarding.routing, WCMPController)
        }
        assert controller_path is not None
        try:
            tables, reports = controller.tables(
                topology,
                name,
                [
                    (leaf.endpoints, amounts[plan.base_id][leaf.id])
                    for plan, leaf in consumers
                ],
            )
        except InputError as error:
            raise materialization_failure(error, controller_path) from error
    if controller is not None and controller.scope == "group":
        assert controller_path is not None
        used = {router for _, table in tables for router in table.programmed}
        for router, (label, tree, _) in controller.trees.items():
            if router not in used:
                raise InputError(
                    (*controller_path, "forwarding_groups", label),
                    f"forwarding_groups.{label}: router {topology.node_names[router]} is programmed toward no destination, so the tree would be ignored",
                    tree,
                )
    by_name = dict(tables)
    parents, resolved = [], []
    # Retain references with identity keys: model subclasses need not be hashable,
    # and their equality must not suppress validation of a different configuration.
    checked_models = {}
    checked_rosters = set()

    def check(config, plan, pair=None):
        key = id(config)
        model = config.routing
        pairs = ()
        roster = None
        if pair is not None and (
            isinstance(model, ngc.CentralizedTE)
            and model.tunnel_count is not None
            or isinstance(model, ngc.ShortestPaths)
            and not model.multipath
            and len(pair[0]) > 1
        ):
            sources, destinations = pair
            # Native argument checks depend on roster arity; graph/options checks
            # are shared by the materialized model as for all other declarations.
            roster = (key, len(sources), len(destinations))
            pairs = ((sources, destinations),)
        if key not in checked_models or (
            roster is not None and roster not in checked_rosters
        ):
            try:
                validate_model(topology, config, pairs=pairs)
            except InputError as exc:
                path = ("demands", name, plan.declaration_ordinal, "forwarding")
                raise materialization_failure(exc, path) from exc
            checked_models[key] = config
            if roster is not None:
                checked_rosters.add(roster)

    pool_for = {
        pool.pair: pool.key for pool in topology._ingresses if pool.pair is not None
    }
    private = (
        {leaf.id: i for i, (_, _, leaf) in enumerate(_roster_rows(plans))}
        if topology._ingresses and not pool_for
        else {}
    )
    compiled = {}
    independent = {}
    for plan, excluded in zip(plans, exclusions, strict=True):
        declaration = plan.forwarding
        path = ("demands", name, plan.declaration_ordinal, "forwarding")
        excluded_nodes, _ = excluded
        if id(declaration) not in compiled:
            compiled[id(declaration)] = named_routes(topology, declaration, path)
        own_named = compiled[id(declaration)]
        first_config = independent.get(id(declaration))
        programmed = isinstance(declaration.routing, WCMPController)
        pinned = isinstance(declaration.routing, (PinnedRoutes, PinnedDAG))
        own_support = (
            isinstance(declaration.routing, CentralizedTE)
            and declaration.routing.support is not None
        )
        for leaf in leaves(plan.root):
            if leaf.endpoints is None:
                continue
            physical_sources = tuple(
                topology.node_id_by_name[node] for node in leaf.endpoints.sources
            )
            targets = tuple(
                topology.node_id_by_name[node] for node in leaf.endpoints.destinations
            )
            for i, node in enumerate(excluded_nodes):
                if node in physical_sources or node in targets:
                    raise InputError(
                        (*path[:-1], "exclude", "nodes", i),
                        f"demand {plan.base_id!r} excludes its own end {topology.node_names[node]!r}",
                        plan.spec.exclude.nodes[i],
                    )
            barred = topology._barred_nodes(physical_sources, targets)
            owner = None
            if leaf._pooled:
                assert isinstance(declaration, Mesh)
                owner = (
                    (private[leaf.id], None)
                    if private
                    else pool_for[
                        declaration.name,
                        tuple(
                            sorted(topology._public_nodes[n] for n in physical_sources)
                        ),
                        min(topology._public_nodes[n] for n in targets),
                    ]
                )
            try:
                if (barred or any(excluded)) and (pinned or own_support):
                    from ngraph.analysis.programs import validate_written_restrictions

                    validate_written_restrictions(
                        topology,
                        declaration,
                        own_named,
                        barred,
                        excluded,
                        whole_links=plan.spec.exclude.links,
                    )
                if programmed:
                    assert controller is not None
                    config = controller.leaf_config(
                        topology,
                        by_name[leaf.endpoints.destinations[0]],
                        leaf.endpoints,
                        barred=barred,
                    )
                elif first_config is not None and not pinned and not own_support:
                    config = first_config
                else:
                    config = materialize_config(
                        topology,
                        own_named,
                        leaf.endpoints,
                        declaration,
                        owner,
                    )
            except InputError as exc:
                raise materialization_failure(exc, path) from exc
            first_config = first_config or config
            pool = None
            if owner is not None:
                pool = PoolMetadata(
                    PoolHead(owner[0]),
                    leaf.endpoints.sources,
                    owner[1],
                )
            pair = (
                (topology.pool_heads[owner],)
                if owner is not None
                else physical_sources,
                targets,
            )
            check(config, plan, pair)
            resolved.append(
                ResolvedDemand(
                    leaf.id,
                    plan.base_id,
                    leaf.endpoints,
                    plan.spec.priority,
                    len(resolved),
                    0,
                    config,
                    pool,
                    pair,
                    None,
                    barred,
                    excluded,
                )
            )
        if first_config is None and not (programmed or pinned):
            try:
                first_config = materialize_config(
                    topology, own_named, Endpoints((), ()), declaration
                )
            except InputError as exc:
                raise materialization_failure(exc, path) from exc
        if first_config is not None and not (programmed or pinned or own_support):
            independent[id(declaration)] = first_config
        if first_config is not None:
            check(first_config, plan)
        parents.append(
            ExpansionParent(
                plan.spec.priority,
                plan.forwarding,
                first_config,
                plan.base_id,
                plan.declaration_ordinal,
                plan.rate,
                plan.root,
            )
        )
    provisional = Roster(name, (), (), tuple(parents))
    amounts, accounting = scaled_expansion(provisional, 1.0, topology.q)
    demands = tuple(
        replace(d, nominal_units=amounts[d.id])
        for d in sorted(resolved, key=lambda d: (d.priority, d.order))
    )
    return Roster(
        name,
        demands,
        accounting,
        tuple(parents),
        tables,
        reports,
        topology.graph.uid(),
        tuple(plans),
        controller,
        topology,
        _public_leaves,
    )


def _public_leaves(roster: Roster) -> tuple[Leaf, ...]:
    topology = roster._topology
    if topology is None:
        return ()
    plans = roster._plans
    exact = {plan.base_id: leaf_amounts(plan.root, plan.rate) for plan in plans}
    units = {row.id: row.nominal_units for row in roster._demands}
    return tuple(
        Leaf(
            plan.base_id,
            branch,
            Flow(
                tuple(
                    topology._public_id_by_name[node] for node in leaf.endpoints.sources
                ),
                tuple(
                    topology._public_id_by_name[node]
                    for node in leaf.endpoints.destinations
                ),
            ),
            plan.spec.priority,
            exact[plan.base_id][leaf.id],
            units[leaf.id],
            plan.forwarding,
        )
        for plan, branch, leaf in _roster_rows(plans)
        if leaf.endpoints is not None
    )
