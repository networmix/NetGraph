"""Resolve declared physical routes, supports and weights into native programs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import cast

import netgraph_core as ngc

from ngraph._errors import (
    InputError,
    InputPath,
    InputTypeError,
    UnitRangeError,
    _ForwardingRestrictionRefusal,
    _MissingWeightRefusal,
    shown,
)
from ngraph.analysis.topology import NamedRoutes, _Topology
from ngraph.analysis.weights import WeightTable, check_support
from ngraph.model._typed_network import DirectedLink
from ngraph.model.demand import (
    CentralizedTE,
    ForwardingModel,
    Mesh,
    PinnedDAG,
    PinnedRoutes,
    RouteSpec,
    ShortestPaths,
)
from ngraph.results import Endpoints


def rebind_native_config(config, topology, previous):
    """Rebind a native support DAG to a case graph's edge IDs."""
    model = config.routing
    if not isinstance(model, ngc.CentralizedTE) or model.support is None:
        return config
    support = model.support
    if support.graph_uid() != previous.graph.uid():
        raise ValueError("support belongs to another graph")
    return ngc.FlowPolicyConfig(
        routing=ngc.CentralizedTE(
            source_allocation=model.source_allocation,
            source_weights=None
            if model.source_weights is None
            else (
                *model.source_weights,
                *([0] * (topology.graph.num_nodes() - previous.graph.num_nodes())),
            ),
            support=dag_from_edges(
                topology.graph,
                tuple(
                    topology._edge_id_by_ref[previous.edge_refs[edge]]
                    for edge in support.via_edges()
                ),
            ),
            tunnel_count=model.tunnel_count,
            prefer_headroom=model.prefer_headroom,
        ),
        admission=config.admission,
    )


def directed_label(topology: _Topology, ref: DirectedLink) -> str:
    link = topology._link_label(ref.link)
    return f"{link} from {topology._public_names[ref.from_]}"


def edge_id(
    topology: _Topology, ref: DirectedLink, label: str, *, path: InputPath = ()
) -> int:
    if not isinstance(ref, DirectedLink):
        raise InputTypeError(path, f"{label}: expected a directed physical link", ref)
    try:
        return topology._directed_edge(ref)
    except InputError as error:
        if not path:
            raise
        raise forwarding_failure(error, path) from error


def node_id(topology: _Topology, ref: int, label: str, *, path: InputPath = ()) -> int:
    if type(ref) is not int:
        raise InputTypeError(path, f"{label}: expected a node index", ref)
    if not 0 <= ref < len(topology.node_names):
        raise InputError(path, f"unknown node {ref!r}", ref)
    return topology._native_nodes[ref]


def forwarding_failure(exc: InputError, path: InputPath) -> InputError:
    """Attach the owning declaration to a structured input refusal."""
    if isinstance(exc, _MissingWeightRefusal):
        return exc.under(path)
    at = (*path, *exc.path)
    if isinstance(exc, UnitRangeError):
        return type(exc)(at, exc.reason, exc.value, exc.q, exc.units)
    return type(exc)(at, exc.reason, exc.value)


def dag_from_edges(graph: ngc.Graph, edges) -> ngc.PredecessorDAG:
    """One native DAG over a set of EdgeIds; validation (cycles included) is native."""
    sources, targets = graph.edge_sources(), graph.edge_destinations()
    by_child = [[] for _ in range(graph.num_nodes())]
    for edge in edges:
        by_child[int(targets[edge])].append(edge)
    offsets, parents, via = [0], [], []
    for group in by_child:
        for edge in sorted(group):
            parents.append(int(sources[edge]))
            via.append(edge)
        offsets.append(len(via))
    return ngc.PredecessorDAG.from_csr(graph, offsets, parents, via)


def support_dag(
    topology: _Topology, spec: Sequence[DirectedLink], label: str
) -> ngc.PredecessorDAG:
    """Bind the written edges and reject cycles before building the native DAG."""
    edges = [edge_id(topology, ref, label, path=(i,)) for i, ref in enumerate(spec)]
    if len(set(edges)) != len(edges):
        raise InputError((), f"{label}: duplicate support edge", spec)
    parents = {}
    children: dict[int, list[int]] = {}
    starts, ends = topology.graph.edge_sources(), topology.graph.edge_destinations()
    for edge in edges:
        source, target = int(starts[edge]), int(ends[edge])
        children.setdefault(source, []).append(target)
        parents.setdefault(source, 0)
        parents[target] = parents.get(target, 0) + 1
    ready = [node for node, degree in parents.items() if not degree]
    visited = 0
    while ready:
        visited += 1
        for child in children.get(ready.pop(), ()):
            parents[child] -= 1
            if not parents[child]:
                ready.append(child)
    if visited != len(parents):
        raise InputError((), f"{label}: support edges contain a cycle", spec)
    return dag_from_edges(topology.graph, edges)


def domain_dag(
    topology: _Topology,
    domain: frozenset[int],
    edge: frozenset[int],
    destination: int,
    mask: ngc.Eligibility,
) -> ngc.PredecessorDAG:
    """The routes toward one BGP-edge destination through one IGP domain.

    Exits are domain nodes with an eligible link to the destination; one
    reverse search from all of them, inside the domain and blind to capacity,
    gives each domain node its nearest exits. The DAG adds every eligible exit
    link and every eligible uplink from another BGP-edge node into a domain
    node that reaches an exit; nothing enters a BGP-edge node but the
    destination, so no other one carries transit. No exit gives an empty DAG.
    """
    graph = topology.graph
    sources, targets = graph.edge_sources(), graph.edge_destinations()
    allowed = mask.edge_allowed()
    usable = [e for e in range(graph.num_edges()) if allowed[e]]
    exit_links = [
        e
        for e in usable
        if int(targets[e]) == destination and int(sources[e]) in domain
    ]
    if not exit_links:
        return dag_from_edges(graph, ())
    inside = ngc.Eligibility.intersect(
        mask,
        graph.eligibility(
            excluded_nodes=[n for n in range(graph.num_nodes()) if n not in domain]
        ),
    )
    search = ngc.spf(
        graph,
        sorted({int(sources[e]) for e in exit_links}),
        ngc.SpfOptions(ngc.Direction.REVERSE, eligibility=inside),
    )
    costs = search.costs
    assert costs is not None
    uplinks = [
        e
        for e in usable
        if int(sources[e]) in edge
        and int(sources[e]) != destination
        and int(targets[e]) in domain
        and costs[int(targets[e])] != ngc.UNREACHABLE
    ]
    tight = [int(e) for e in search.dag.via_edges()]
    return dag_from_edges(graph, {*tight, *exit_links, *uplinks})


def explicit_weights(
    topology: _Topology, spec: Sequence[tuple[DirectedLink, int]], label: str
) -> tuple[int, ...]:
    """Read a table: a router that lists no weight splits equally.

    The unlisted edges of a router that does list weights get zero here. They
    carry nothing, because `ngraph.analysis.weights` refuses such an edge
    wherever it is a next hop. Duplicates are errors, never summed.
    """
    listed = {ref.from_ for ref, _ in spec if isinstance(ref, DirectedLink)}
    values = [
        int(not isinstance(ref, DirectedLink) or ref.from_ not in listed)
        for ref in topology.edge_refs
    ]
    seen = set()
    for i, (ref, weight) in enumerate(spec):
        edge = edge_id(topology, ref, label, path=(i, 0))
        if edge in seen:
            raise InputError(
                (i, 0), f"duplicate weight for {directed_label(topology, ref)}", ref
            )
        seen.add(edge)
        values[edge] = weight
    return tuple(values)


def hop_index(topology: _Topology) -> dict[tuple[int, int], int]:
    """Bind pinned node hops once in preparation metrics, even on a case graph."""
    allowed = topology.disabled.edge_allowed()
    sources = topology.graph.edge_sources()
    destinations = topology.graph.edge_destinations()
    best: dict[tuple[int, int], tuple[int, int, int]] = {}
    for i, ref in enumerate(topology.edge_refs):
        if isinstance(ref, DirectedLink) and allowed[i]:
            pair = (int(sources[i]), int(destinations[i]))
            side = topology._link_side(ref)
            candidate = (int(topology._link_metric[ref.link, side]), ref.link, i)
            if pair not in best or candidate < best[pair]:
                best[pair] = candidate
    return {pair: candidate[2] for pair, candidate in best.items()}


def route_definition(
    topology: _Topology,
    spec: RouteSpec,
    supports: Mapping[str, ngc.PredecessorDAG],
    hops_by_pair: Mapping[tuple[int, int], int],
    label: str,
) -> ngc.RouteDefinition:
    if spec.support is not None:
        assert spec.head is not None
        head = node_id(topology, spec.head, label, path=("head",))
        if spec.support not in supports:
            raise InputError(("support",), "unknown support", spec.support)
        route = supports[spec.support]
    elif spec.nodes is not None:
        head = node_id(topology, spec.nodes[0], label, path=("nodes", 0))
        hops = []
        seen = {head}
        sender = head
        for i, target in enumerate(spec.nodes[1:], 1):
            at = ("nodes", i)
            node = node_id(topology, target, label, path=at)
            if (sender, node) not in hops_by_pair:
                raise InputError(
                    at,
                    f"{label}: no usable physical hop {topology.node_names[sender]}->{topology.node_names[node]}",
                    target,
                )
            if node in seen:
                raise InputError(
                    at, f"{label}: a node is repeated in the route", target
                )
            seen.add(node)
            hops.append([hops_by_pair[sender, node]])
            sender = node
        route = ngc.Path(topology.graph, hops)
    else:
        assert spec.links is not None
        ends = []
        for i, link in enumerate(spec.links):
            if not 0 <= link < len(topology.link_edges):
                raise InputError(("links", i), "unknown physical link", link)
            ends.append(
                (int(topology._link_source[link]), int(topology._link_target[link]))
            )
        if len(ends) == 1:
            assert spec.head is not None
            head = node_id(topology, spec.head, label, path=("head",))
        else:
            starts = set(ends[0]) - set(ends[1])
            if len(starts) != 1:
                raise InputError(
                    ("links", 1),
                    "the first two links must share exactly one end",
                    spec.links[1],
                )
            (head,) = starts
            if spec.head is not None:
                reason = (
                    "head disagrees with the link walk"
                    if spec.head != head
                    else "omit head on a multi-link route"
                )
                raise InputError(("head",), reason, spec.head)
        hops = []
        allowed = topology.disabled.edge_allowed()
        sender = head
        seen = {head}
        for i, (link, (a, b)) in enumerate(zip(spec.links, ends, strict=True)):
            if sender not in (a, b):
                path = ("head",) if len(ends) == 1 else ("links", i)
                raise InputError(
                    path, "link does not continue from the sending node", link
                )
            edge = topology.link_edges[link][int(sender == b)]
            if not allowed[edge]:
                raise InputError(
                    ("links", i), "direction has capacity 0 or is excluded", link
                )
            sender = b if sender == a else a
            if sender in seen:
                raise InputError(
                    ("links", i), f"{label}: a node is repeated in the route", link
                )
            seen.add(sender)
            hops.append([edge])
        route = ngc.Path(topology.graph, hops)
    return ngc.RouteDefinition(head, route, weight=spec.weight)


def compile_named(topology, *, routes=None, supports=None, weights=None, path=()):
    """Validate all named references and own one native value per graph/name."""

    def compile_each(specs, kind, label_kind, build):
        compiled = {}
        for name, spec in (specs or {}).items():
            label = f"{label_kind}.{name}"
            try:
                compiled[name] = build(spec, label)
            except InputError as exc:
                if not path:
                    raise
                raise forwarding_failure(exc, (*path, kind, name)) from exc
        return MappingProxyType(compiled)

    compiled_supports = compile_each(
        supports,
        "supports",
        "support",
        lambda spec, label: support_dag(topology, spec, label),
    )
    compiled_weights = compile_each(
        weights,
        "weights",
        "weights",
        lambda spec, label: explicit_weights(topology, spec, label),
    )
    hops = (
        hop_index(topology)
        if any(spec.nodes is not None for spec in (routes or {}).values())
        else {}
    )
    return NamedRoutes(
        MappingProxyType(dict(routes or {})),
        compile_each(
            routes,
            "routes",
            "route",
            lambda spec, label: route_definition(
                topology, spec, compiled_supports, hops, label
            ),
        ),
        compiled_supports,
        compiled_weights,
        MappingProxyType(
            {name: WeightTable(dict(spec)) for name, spec in (weights or {}).items()}
        ),
    )


def compile_forwarding(topology, model: ForwardingModel | Mesh, path) -> NamedRoutes:
    """Bind the physical declarations owned by a forwarding."""
    named = compile_named(
        topology,
        routes=model.routes if isinstance(model, ForwardingModel) else None,
        supports=model.supports,
        weights=model.weights if isinstance(model, ForwardingModel) else None,
        path=path,
    )
    routing = model.routing
    try:
        if isinstance(routing, (PinnedRoutes, PinnedDAG)):
            validate_pinned(routing, named)
        if (
            isinstance(routing, (PinnedRoutes, PinnedDAG, ShortestPaths))
            and routing.edge_weights is not None
        ):
            if routing.edge_weights not in named.weights:
                raise InputError(
                    ("routing", "edge_weights"), "unknown weights", routing.edge_weights
                )
        if (
            isinstance(routing, CentralizedTE)
            and routing.support is not None
            and routing.support not in named.supports
        ):
            raise InputError(("routing", "support"), "unknown support", routing.support)
    except InputError as error:
        raise forwarding_failure(error, path) from error
    return named


def validate_pinned(declaration: PinnedRoutes | PinnedDAG, named: NamedRoutes):
    """Check graph-bound names and split context."""
    if isinstance(declaration, PinnedDAG):
        if declaration.support not in named.supports:
            raise InputError(
                ("routing", "support"), "unknown support", declaration.support
            )
        return
    for i, name in enumerate(declaration.routes):
        if name not in named.routes:
            raise InputError(
                ("routing", "routes", i), f"unknown route {shown(name)}", name
            )
    if not any(
        named.route_specs[name].support is not None for name in declaration.routes
    ):
        for field in ("allocation", "edge_weights", "residual"):
            if (value := getattr(declaration, field)) is not None:
                raise InputError(
                    ("routing", field),
                    "pinned split fields require a support route",
                    value,
                )


def _check_written_edges(
    topology, barred, excluded, edges, path, operand, name, *, whole_links
):
    starts = topology.graph.edge_sources()
    ends = topology.graph.edge_destinations()
    barred = set(barred)
    nodes, directions = map(set, excluded)
    for edge in edges:
        for node in (int(starts[edge]), int(ends[edge])):
            if node in nodes:
                router = topology.node_names[node]
                raise _ForwardingRestrictionRefusal(
                    path, f"{operand} traverses excluded router {router!r}", name
                )
            if node in barred:
                router = topology.node_names[node]
                domains = topology._domain_labels(node)
                raise _ForwardingRestrictionRefusal(
                    path,
                    f"{operand} traverses barred router {router!r} in non-transit domain(s) {domains}",
                    name,
                )
        if edge in directions:
            ref = topology.edge_refs[edge]
            assert isinstance(ref, DirectedLink)
            element = (
                f"link {topology._link_label(ref.link)}"
                if ref.link in whole_links
                else f"direction {directed_label(topology, ref)}"
            )
            raise _ForwardingRestrictionRefusal(
                path, f"{operand} traverses excluded {element}", name
            )


def validate_written_restrictions(
    topology, declaration, named, barred, excluded=((), ()), *, whole_links=()
):
    """Refuse an authored route/support before Core can trim it."""
    if not barred and not any(excluded):
        return
    model = declaration.routing
    if isinstance(model, (PinnedDAG, CentralizedTE)) and model.support is not None:
        name = model.support
        _check_written_edges(
            topology,
            barred,
            excluded,
            named.supports[name].via_edges(),
            ("routing", "support"),
            f"support {name!r}",
            name,
            whole_links=whole_links,
        )
    elif isinstance(model, PinnedRoutes):
        for i, name in enumerate(model.routes):
            route = named.routes[name].route
            support = named.route_specs[name].support
            operand = (
                f"route {name!r}"
                if support is None
                else f"route {name!r} (support {support!r})"
            )
            edges = (
                (edge for hop in route.hops() for edge in hop)
                if isinstance(route, ngc.Path)
                else route.via_edges()
            )
            _check_written_edges(
                topology,
                barred,
                excluded,
                edges,
                ("routing", "routes", i),
                operand,
                name,
                whole_links=whole_links,
            )


def _route_ends(topology, named, name, sources, targets):
    spec = named.route_specs[name]
    definition = named.routes[name]
    route = definition.route
    root = ("routes", name)
    head = definition.head
    head_path = (
        ("nodes", 0)
        if spec.nodes is not None
        else ("head",)
        if spec.head is not None
        else ("links", 0)
    )
    if head not in sources:
        name_at_head = topology.node_names[head]
        raise InputError(
            (*root, *head_path), f"head {name_at_head} is not a source", name_at_head
        )
    ends = topology.graph.edge_destinations()
    if isinstance(route, ngc.Path):
        destination = route.destination()
        if destination not in targets:
            tail = (
                ("nodes", len(spec.nodes) - 1)
                if spec.nodes is not None
                else ("links", len(cast(Sequence[int], spec.links)) - 1)
            )
            address = topology.node_names[destination]
            raise InputError(
                (*root, *tail),
                f"the path ends at {address}, not at a destination",
                address,
            )
        for i, hop in enumerate(route.hops()[:-1]):
            node = int(ends[hop[0]])
            if node in targets:
                tail = ("nodes", i + 1) if spec.nodes is not None else ("links", i)
                address = topology.node_names[node]
                raise InputError(
                    (*root, *tail),
                    "the path meets a destination before its end",
                    address,
                )
        return
    starts = topology.graph.edge_sources()
    children: dict[int, list[int]] = {}
    for edge in route.via_edges():
        children.setdefault(int(starts[edge]), []).append(int(ends[edge]))
    pending = [head]
    reached = {head}
    while pending:
        for node in children.get(pending.pop(), ()):
            if node in targets:
                return
            if node not in reached:
                reached.add(node)
                pending.append(node)
    raise InputError(
        (*root, "support"), "no walk from the route head to a destination", spec.support
    )


def pinned_config(
    topology: _Topology,
    endpoints: Endpoints,
    declaration: PinnedRoutes | PinnedDAG,
    named: NamedRoutes,
    admission: ngc.Admission,
) -> ngc.FlowPolicyConfig:
    vector = (
        None
        if declaration.edge_weights is None
        else named.vector(declaration.edge_weights)
    )
    residual = None
    if declaration.residual is not None:
        caps = topology.graph.edge_capacity_units()
        residual = [0] * len(caps)
        pairs = cast(tuple[tuple[int, int], ...], declaration.residual)
        if len(pairs) != len(topology.link_edges):
            raise InputError(
                ("routing", "residual"),
                "one residual pair is required per physical link",
                declaration.residual,
            )
        for link, (values, edges) in enumerate(
            zip(pairs, topology.link_edges, strict=True)
        ):
            for direction, (units, edge) in enumerate(zip(values, edges, strict=True)):
                if units > caps[edge]:
                    raise InputError(
                        ("routing", "residual", link, direction),
                        "above the direction's capacity",
                        units,
                    )
                residual[edge] = units
    basis = None
    if declaration.allocation == "weighted":
        basis = (
            ngc.WeightBasis.EXPLICIT
            if vector is not None
            else ngc.WeightBasis.RESIDUAL_SNAPSHOT
            if residual is not None
            else ngc.WeightBasis.CAPACITY
        )
    sources = [topology.node_id_by_name[n] for n in endpoints.sources]
    targets = [topology.node_id_by_name[n] for n in endpoints.destinations]
    allocation = (
        None
        if declaration.allocation is None
        else ngc.RouteAllocation.__members__[declaration.allocation.upper()]
    )
    table = declaration.edge_weights
    if isinstance(declaration, PinnedDAG):
        if table is not None:
            for source in sources:
                check_support(
                    topology,
                    named.tables[table],
                    table,
                    source,
                    targets,
                    named.supports[declaration.support],
                )
        program = ngc.ForwardingProgram.from_dag(
            topology.graph,
            sources,
            targets,
            named.supports[declaration.support],
            allocation=allocation,
            weight_basis=basis,
            edge_weights=vector,
            residual=residual,
        )
    else:
        for name in declaration.routes:
            _route_ends(topology, named, name, sources, targets)
            support = named.route_specs[name].support
            if table is not None and support is not None:
                check_support(
                    topology,
                    named.tables[table],
                    table,
                    named.routes[name].head,
                    targets,
                    named.supports[support],
                )
        program = ngc.ForwardingProgram.from_routes(
            topology.graph,
            sources,
            targets,
            [named.routes[name] for name in declaration.routes],
            allocation=allocation,
            weight_basis=basis,
            edge_weights=vector,
            residual=residual,
        )
    return ngc.FlowPolicyConfig(routing=ngc.Pinned(program), admission=admission)
