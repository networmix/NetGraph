"""The WCMP controller: one destination-wide weight table per demand set and destination.

A routing domain (an IGP domain and the BGP-edge routers around it) gives
each destination one DAG of routes. The controller programs the source
routers of the ``SHORTEST_PATHS_WCMP`` demands toward that destination:
``next_hop`` weights their next hops by progressive filling, ``group`` uses
their declared forwarding groups, whose root shares are fixed caps. Every
other router keeps equal-cost splitting (ECMP). Each demand forwards on the
one table through its own native program; nothing here forwards traffic.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from math import gcd, lcm
from types import MappingProxyType
from typing import cast

import netgraph_core as ngc

from ngraph._errors import InputError, _ForwardingRestrictionRefusal
from ngraph.analysis.flow_results import DeadCap
from ngraph.analysis.programs import (
    dag_from_edges,
    directed_label,
    domain_dag,
    edge_id,
    forwarding_failure,
    node_id,
)
from ngraph.analysis.topology import _Topology
from ngraph.model._typed_network import DirectedLink
from ngraph.model.demand import (
    ForwardingGroup,
    WCMPController,
)
from ngraph.results import (
    Endpoints,
    MemberWeight,
    ProgrammedRouter,
    SourceWeight,
    TableReport,
    WeightApproximation,
)
from ngraph.utils.values import LIMIT


@dataclass(frozen=True)
class DestinationTable:
    """The controller's table toward one destination, on one prepared graph.

    ``weights`` is the one weight vector, by EdgeId: programmed rows carry
    their integer weights, other DAG routers weight 1 on every member.
    ``encoding`` is how the table reaches native forwarding (EQUAL when every
    programmed row that receives traffic is equal and positive).
    ``approximations`` hold each router whose exact weights reached 2^62, with
    the largest relative error of its apportioned shares; for ``all_routers``,
    the one source vector's entry names the source with the largest error.
    ``source_weights`` holds each ``all_routers`` source's nominal physical
    demand and its integer weight. ``leaves`` are the (sources, exact amount)
    the table was built from, so a failure case can build its own.

    A failure case's group table keeps a dead root group's members at their
    nominal shares: ``dropped`` are those members, where its forwarding drops
    the traffic (``holes`` excludes them), and ``dead_caps`` the dead groups.
    """

    destination: int
    dag: ngc.PredecessorDAG
    weights: tuple[int, ...]
    encoding: ngc.RouteAllocation
    programmed: tuple[int, ...]
    approximations: tuple[WeightApproximation, ...]
    source_weights: tuple[tuple[int, Fraction, int], ...] | None = None
    leaves: tuple[tuple[tuple[int, ...], Fraction], ...] = ()
    dropped: tuple[int, ...] = ()
    dead_caps: tuple[DeadCap, ...] = ()
    holes: ngc.Eligibility | None = None


def apportion(exact: Sequence[int], total: int) -> list[int]:
    """Highest averages over ``total`` units with one unit reserved per positive member.

    Equal to giving every positive member one unit, then each further unit to
    the largest ``weight / (held + 1)``, earlier member on ties; computed from
    the proportional floor, then adjusted by the same quotients.
    """
    whole = sum(exact)
    held = [max(1, total * value // whole) if value else 0 for value in exact]
    positive = [i for i, value in enumerate(exact) if value]
    while sum(held) > total:
        j = min(
            (i for i in positive if held[i] > 1),
            key=lambda i: (Fraction(exact[i], held[i]), -i),
        )
        held[j] -= 1
    while sum(held) < total:
        i = max(positive, key=lambda i: (Fraction(exact[i], held[i] + 1), -i))
        held[i] += 1
    return held


def _reduced(values: Sequence[Fraction]) -> list[int]:
    """Nonnegative exact ratios as integers, by common denominator and gcd."""
    if not any(values):
        return [0] * len(values)
    scale = lcm(*(value.denominator for value in values))
    exact = [int(value * scale) for value in values]
    common = gcd(*exact)
    return [value // common for value in exact]


def apportioned(shares: Sequence[Fraction]) -> tuple[list[int], dict[int, Fraction]]:
    """Exact rational shares as reduced integers, and their errors by member.

    Weights that reach 2^62 are apportioned over a total of 2^62 - 1: every
    positive member first holds one unit, then each unit goes to the largest
    ``share / (held + 1)``, earlier member on ties. The second value holds each
    positive member's relative error of its normalized share (empty when exact).
    """
    exact = _reduced(shares)
    if not any(exact) or max(exact) < LIMIT:
        return exact, {}
    total = LIMIT - 1
    whole = sum(exact)
    held = apportion(exact, total)
    errors = {
        i: abs(Fraction(held[i], total) - Fraction(exact[i], whole))
        / Fraction(exact[i], whole)
        for i, value in enumerate(exact)
        if value
    }
    return held, errors


def integer_weights(shares: Sequence[Fraction]) -> tuple[list[int], Fraction | None]:
    """``apportioned`` with the largest relative error (None when exact)."""
    held, errors = apportioned(shares)
    return held, max(errors.values()) if errors else None


def fill(columns: Sequence[Mapping[int, Fraction]], alone, capacity):
    """Normalized progressive filling of one router's members.

    Every active member grows in proportion to what it carries alone; when an
    edge saturates, every active member using it stops. Members that carry
    nothing alone get 0.
    """
    x = [Fraction(0)] * len(columns)
    active = [i for i, value in enumerate(alone) if value > 0]
    frozen: dict[int, Fraction] = {}
    while active:
        rate: dict[int, Fraction] = {}
        for i in active:
            for edge, share in columns[i].items():
                rate[edge] = rate.get(edge, Fraction(0)) + alone[i] * share
        level = min(
            (int(capacity[edge]) - frozen.get(edge, 0)) / value
            for edge, value in rate.items()
        )
        saturated = {
            edge
            for edge, value in rate.items()
            if frozen.get(edge, 0) + level * value == int(capacity[edge])
        }
        remaining = []
        for i in active:
            if saturated.isdisjoint(columns[i]):
                remaining.append(i)
                continue
            x[i] = level * alone[i]
            for edge, share in columns[i].items():
                frozen[edge] = frozen.get(edge, Fraction(0)) + x[i] * share
        active = remaining
    return x


def _live(child, alive) -> bool:
    if child.edge is not None:
        return alive[child.edge]
    return any(_live(c, alive) for c in child.children if c.share > 0)


def flatten(tree: ForwardingGroup, members: Mapping, alive: Mapping) -> list[Fraction]:
    """Each member's share of the router's traffic under the fixed root caps.

    ``members`` maps each declared leaf ``DirectedLink`` to its index; each
    root group re-flattens over its live members only, within its own cap.
    """
    out = [Fraction(0)] * len(members)
    total = sum(group.share for group in tree.groups)

    def visit(children, fraction):
        counted = [c for c in children if c.share > 0 and _live(c, alive)]
        denominator = sum(c.share for c in counted)
        for child in counted:
            share = fraction * child.share / denominator
            if child.edge is not None:
                out[members[child.edge]] += share
            else:
                visit(child.children, share)

    for group in tree.groups:
        if group.share > 0:
            if group.edge is None:
                visit(group.children, group.share / total)
            elif alive[group.edge]:
                out[members[group.edge]] += group.share / total
    return out


@dataclass(frozen=True)
class ControllerSetup:
    """The controller declaration resolved on one prepared graph."""

    scope: str
    domain: frozenset[int]
    edge: frozenset[int]
    # By router: the tree's name, the tree and its leaves in declaration order.
    trees: Mapping[int, tuple[str, ForwardingGroup, tuple[DirectedLink, ...]]]

    def check_leaf(
        self, topology: _Topology, endpoints: Endpoints, label: str, name: str | None
    ) -> None:
        """Refuse a programmed demand the declared domain cannot place."""
        destinations = endpoints.destinations
        if len(destinations) != 1:
            raise InputError(
                ("destinations",),
                f"{label}: the WCMP controller needs one destination router",
                destinations,
            )
        target = topology.node_id_by_name[destinations[0]]
        if target not in self.edge:
            raise InputError(
                ("routing", "bgp_edge"),
                f"{label}: destination {destinations[0]} is not in routing.bgp_edge",
                destinations[0],
            )
        sources = tuple(
            topology.node_id_by_name[source] for source in endpoints.sources
        )
        outside = [
            topology.node_names[node]
            for node in sources
            if node not in self.domain | self.edge
        ]
        if outside:
            raise InputError(
                ("routing", "igp_domain"),
                f"{label}: sources {outside} are in neither routing.igp_domain nor routing.bgp_edge",
                outside,
            )
        for node in topology._barred_nodes(sources, (target,)):
            if node in self.domain:
                owner = "" if name is None else f" for routing domain {name!r}"
                router = topology.node_names[node]
                domains = topology._domain_labels(node)
                raise _ForwardingRestrictionRefusal(
                    ("routing", "igp_domain"),
                    f"WCMP controller{owner} has barred router {router!r} "
                    f"in its igp_domain (non-transit domain(s) {domains})",
                    node,
                )

    def tables(self, topology, set_name, consumers):
        """One table and its report per destination of a demand set.

        ``consumers`` holds (endpoints, exact physical amount) per leaf.
        """
        by_destination: dict[str, list[tuple[tuple[int, ...], Fraction]]] = {}
        for endpoints, amount in consumers:
            by_destination.setdefault(endpoints.destinations[0], []).append(
                (tuple(topology.node_id_by_name[n] for n in endpoints.sources), amount)
            )
        tables, reports = [], []
        # Destinations in native node order: address order, as the model lists them.
        for name, leaves in sorted(
            by_destination.items(), key=lambda item: topology.node_id_by_name[item[0]]
        ):
            table, members = destination_table(
                topology,
                self,
                set_name,
                topology.node_id_by_name[name],
                leaves,
                topology.disabled,
            )
            tables.append((name, replace(table, leaves=tuple(leaves))))
            reports.append(table_report(topology, table, members))
        return tuple(tables), tuple(reports)

    def leaf_config(
        self,
        topology: _Topology,
        table: DestinationTable,
        endpoints,
        black_holes: ngc.Eligibility | None = None,
        *,
        barred: tuple[int, ...] = (),
    ) -> ngc.FlowPolicyConfig:
        """One demand's native program on the shared table, with its own endpoints.

        A failure case's table forwards with the case's failures and the
        table's dropped members as black holes.
        """
        dag = table.dag
        if barred:
            # Transit is part of the installed route, not a delivery failure.
            # Trim each leaf's program without changing the shared table.
            edges = dag.via_edges()
            allowed = topology.graph.eligibility(excluded_nodes=barred).edge_allowed()
            kept = edges[allowed[edges]]
            if len(kept) != len(edges):
                dag = dag_from_edges(topology.graph, kept)
        weighted = table.encoding == ngc.RouteAllocation.WEIGHTED
        program = ngc.ForwardingProgram.from_dag(
            topology.graph,
            [topology.node_id_by_name[name] for name in endpoints.sources],
            [topology.node_id_by_name[name] for name in endpoints.destinations],
            dag,
            allocation=ngc.RouteAllocation.WEIGHTED if weighted else None,
            weight_basis=ngc.WeightBasis.EXPLICIT if weighted else None,
            edge_weights=table.weights if weighted else None,
        )
        if black_holes is not None and table.holes is not None:
            black_holes = ngc.Eligibility.intersect(black_holes, table.holes)
        return ngc.FlowPolicyConfig(
            routing=ngc.Pinned(program, black_holes=black_holes),
            admission=ngc.Admission.LOSSLESS,
        )

    def case_tables(self, topology, demands, mask, *, marks=None, context=""):
        """Each destination's table of a demand set in one failure case.

        Converged tables are built on the failed topology. ``context``
        names the case and state in a refusal.
        """
        return {
            name: destination_table(
                topology,
                self,
                demands.name,
                nominal.destination,
                nominal.leaves,
                mask,
                nominal=nominal if self.scope == "group" else None,
                marks=marks,
                context=context,
            )[0]
            for name, nominal in demands._destination_tables
        }

    def check_case_tables(self, topology, demands):
        """Refuse group convergence at a programmed router inside the domain."""
        if self.scope != "group":
            return
        for _, table in demands._destination_tables:
            for router in table.programmed:
                if router in self.domain:
                    raise InputError(
                        ("forwarding_groups", self.trees[router][0]),
                        f"forwarding_groups.{self.trees[router][0]}: router "
                        f"{topology.node_names[router]} is inside routing.igp_domain; "
                        "computed cases need programmed routers at the BGP edge",
                        topology.node_names[router],
                    )


def _population(topology, indices, label) -> frozenset[int]:
    if not indices:
        raise InputError((), f"{label}: empty selection", indices)
    return frozenset(
        node_id(topology, ref, label, path=(i,)) for i, ref in enumerate(indices)
    )


def _check_children(topology, router, children, label, positive, leaves, path):
    if positive and all(child.share == 0 for child in children):
        raise InputError(
            path,
            f"a positive share at router {topology.node_names[router]} has only zero child shares",
            children,
        )
    sources = topology.graph.edge_sources()
    for j, child in enumerate(children):
        child_label = f"{label}.children[{j}]"
        child_path = (*path, "children", j)
        if child.edge is None:
            _check_children(
                topology,
                router,
                child.children,
                child_label,
                positive and child.share > 0,
                leaves,
                child_path,
            )
            continue
        at = (*child_path, "edge")
        edge = edge_id(topology, child.edge, f"{child_label}.edge", path=at)
        if int(sources[edge]) != router:
            raise InputError(
                at,
                f"{child_label}.edge: {directed_label(topology, child.edge)} "
                f"does not leave router {topology.node_names[router]}",
                child.edge,
            )
        if child.edge in leaves:
            raise InputError(
                at,
                f"{child_label}.edge: {directed_label(topology, child.edge)} "
                f"is also declared at {leaves[child.edge]}",
                child.edge,
            )
        leaves[child.edge] = child_label


def _trees(topology, declared):
    """Every declared tree, checked in every scope, by router id."""
    trees: dict[int, tuple[str, ForwardingGroup, tuple[DirectedLink, ...]]] = {}
    for i, tree in enumerate(declared):
        name = tree.name or (
            topology._public_names[tree.router]
            if tree.router < len(topology.node_names)
            else str(tree.router)
        )
        label = f"forwarding_groups.{name}"
        path = ("controller", "forwarding_groups", i)
        router = node_id(
            topology, tree.router, f"{label}.router", path=(*path, "router")
        )
        if router in trees:
            raise InputError(
                (*path, "router"),
                f"{label}: router {topology.node_names[router]} already has the tree "
                f"forwarding_groups.{trees[router][0]}",
                tree.router,
            )
        leaves: dict = {}
        for i, group in enumerate(tree.groups):
            group_label = f"{label}.groups[{i}]"
            _check_children(
                topology,
                router,
                group.children if group.edge is None else (group,),
                group_label,
                group.share > 0,
                leaves,
                (*path, "groups", i),
            )
        if sum(group.share for group in tree.groups) == 0:
            raise InputError(
                (*path, "groups"),
                f"{label}: the root group shares of router {topology.node_names[router]} sum to zero",
                tree.groups,
            )
        trees[router] = (name, tree, tuple(leaves))
    return MappingProxyType(trees)


def compile_setup(topology: _Topology, controller: WCMPController) -> ControllerSetup:
    """Resolve the domain populations and check every forwarding group once."""

    def population(name, value):
        try:
            return _population(topology, value, f"routing.{name}")
        except InputError as exc:
            raise forwarding_failure(exc, ("routing", name)) from exc

    domain = population("igp_domain", controller.igp_domain)
    edge = population("bgp_edge", controller.bgp_edge)
    both = sorted(topology.node_names[n] for n in domain & edge)
    if both:
        raise InputError(
            ("routing", "igp_domain"),
            f"nodes {both} are in both igp_domain and bgp_edge",
            controller.igp_domain,
        )
    trees = _trees(topology, controller.forwarding_groups)
    return ControllerSetup(controller.scope, domain, edge, trees)


def member_column(graph, rows, edge, t) -> tuple[dict[int, Fraction], Fraction]:
    """The load one unit entering ``edge`` puts on every edge, and what it carries alone.

    ``rows`` are the table's rows so far: finalized programmed rows, and every
    member at other routers. A unit that meets a zero-capacity edge, or stops
    at a router other than t with no member, carries nothing alone.
    """
    capacity = graph.edge_capacity_units()
    reached, held, load = propagate(
        graph,
        rows,
        {int(graph.edge_destinations()[edge]): Fraction(1)},
        reached_only=True,
    )
    column = {edge: Fraction(1), **load}
    if any(held[n] > 0 for n in reached if n != t and not rows.get(n)):
        return column, Fraction(0)
    return column, min(
        Fraction(int(capacity[e])) / share for e, share in column.items()
    )


def _heights(graph, members, t):
    """Longest hop distance to t over the DAG's members, in reverse topological order."""
    targets = graph.edge_destinations()
    parents: dict[int, list[int]] = {}
    for node, edges in members.items():
        for edge in edges:
            parents.setdefault(int(targets[edge]), []).append(node)
    waiting = {node: len(edges) for node, edges in members.items()}
    height, ready = {t: 0}, [t]
    while ready:
        child = ready.pop()
        for node in parents.get(child, ()):
            height[node] = max(height.get(node, 0), height[child] + 1)
            waiting[node] -= 1
            if waiting[node] == 0:
                ready.append(node)
    return height


def _group_shares(
    topology, setup, t, router, members, alone, nominal=None, ordinary=()
):
    """The router's members and their shares under the fixed root caps.

    With the ``nominal`` table (a failure case), a declared leaf that is no
    member is dead, and a root group with no live member keeps its nominally
    live leaves at their nominal shares within its cap; those members and the
    groups' caps are returned too.
    """
    if router not in setup.trees:
        raise InputError(
            ("forwarding_groups",),
            f"forwarding_groups: router {topology.node_names[router]} is programmed "
            f"toward {topology.node_names[t]} but declares no tree",
            topology.node_names[router],
        )
    name, tree, declared = setup.trees[router]
    index = {topology.edge_refs[e]: i for i, e in enumerate(members)}
    missing = [ref for ref in index if ref not in declared]
    extra = [] if nominal else [ref for ref in declared if ref not in index]
    if missing or extra:
        raise InputError(
            ("forwarding_groups", name),
            f"forwarding_groups.{name}: router {topology.node_names[router]} toward "
            f"{topology.node_names[t]}: members missing from the tree "
            f"{[directed_label(topology, r) for r in missing]}, leaves that are not "
            f"members {[directed_label(topology, r) for r in extra]}",
            tree,
        )
    alive = dict.fromkeys(declared, False)
    alive.update(
        (topology.edge_refs[e], value > 0)
        for e, value in zip(members, alone, strict=True)
    )
    dead = [
        i
        for i, group in enumerate(tree.groups)
        if group.share > 0 and not _live(group, alive)
    ]
    # A preference removes a group from the planned table. A physically
    # dead group still keeps its share for delivery, as on other failed cases.
    omitted = {
        i for i in dead if any(ref in ordinary for ref in _leaves((tree.groups[i],)))
    }
    dead = [i for i in dead if i not in omitted]
    if nominal is not None and dead:
        total = sum(
            group.share for i, group in enumerate(tree.groups) if i not in omitted
        )
        retained = []
        for i in dead:
            for ref in _leaves((tree.groups[i],)):
                edge = edge_id(topology, ref, f"forwarding_groups.{name}")
                alive[ref] = nominal.weights[edge] > 0
                if alive[ref]:
                    retained.append(edge)
        edges = sorted({*members, *retained})
        index = {topology.edge_refs[e]: i for i, e in enumerate(edges)}
        caps = tuple(
            DeadCap(
                topology._public_nodes[t],
                topology._public_nodes[router],
                i,
                tree.groups[i].share / total,
            )
            for i in dead
        )
        return (
            edges,
            flatten(tree, index, alive),
            tuple(retained),
            caps,
        )
    if dead:
        # Lossless admission would stop at the first unit sent into the group.
        raise InputError(
            ("forwarding_groups", name, "groups", dead[0]),
            f"no member can carry traffic from router {topology.node_names[router]} toward "
            f"{topology.node_names[t]}",
            tree.groups[dead[0]],
        )
    return members, flatten(tree, index, alive), (), ()


def _leaves(children):
    for child in children:
        if child.edge is not None:
            yield child.edge
        else:
            yield from _leaves(child.children)


def destination_table(
    topology,
    setup,
    set_name,
    t,
    leaves,
    mask,
    *,
    nominal: DestinationTable | None = None,
    marks: ngc.Eligibility | None = None,
    context="",
) -> tuple[DestinationTable, dict[int, list[int]]]:
    """The one table toward t and its members by router, from the leaves' (sources, exact amount).

    ``next_hop`` and ``group`` program the sources of positive leaves,
    downstream first; ``all_routers`` programs every router from one flow.
    A failure case's group table passes its ``nominal`` table: dead root
    groups keep their caps (`_group_shares`).
    """
    graph = topology.graph
    sources = graph.edge_sources()
    capacity = graph.edge_capacity_units()
    dag = domain_dag(topology, setup.domain, setup.edge, t, mask)
    ordinary: dict[int, set[DirectedLink]] = {}
    if marks is not None:
        clear = domain_dag(
            topology,
            setup.domain,
            setup.edge,
            t,
            ngc.Eligibility.intersect(mask, marks),
        )
        clean_edges = [int(edge) for edge in clear.via_edges()]
        clear_nodes = {int(sources[edge]) for edge in clean_edges}
        kept = []
        for raw in dag.via_edges():
            edge = int(raw)
            node = int(sources[edge])
            if node not in clear_nodes:
                kept.append(edge)
            elif setup.scope == "group" and capacity[edge] > 0:
                ref = topology.edge_refs[edge]
                assert isinstance(ref, DirectedLink)
                ordinary.setdefault(node, set()).add(ref)
        dag = dag_from_edges(graph, (*kept, *clean_edges))
    members: dict[int, list[int]] = {}
    for edge in sorted(int(e) for e in dag.via_edges()):
        members.setdefault(int(sources[edge]), []).append(edge)
    rows = {node: [(e, 1) for e in edges] for node, edges in members.items()}
    weights = [0] * graph.num_edges()
    for edges in members.values():
        for edge in edges:
            weights[edge] = 1
    if setup.scope == "all_routers":
        table = _all_routers(topology, set_name, t, dag, members, rows, weights, leaves)
        return table, members
    programmed = {s for sources, amount in leaves if amount > 0 for s in sources}
    heights = _heights(graph, members, t)
    order = sorted(
        (r for r in programmed if r in members), key=lambda r: (heights[r], r)
    )
    approximations, dropped, caps = [], [], []
    for router in order:
        columns, alone = [], []
        for edge in members[router]:
            column, value = member_column(graph, rows, edge, t)
            columns.append(column)
            alone.append(value)
        if setup.scope == "next_hop":
            shares = fill(columns, alone, capacity)
        else:
            members[router], shares, retained, dead = _group_shares(
                topology,
                setup,
                t,
                router,
                members[router],
                alone,
                nominal,
                ordinary.get(router, ()),
            )
            dropped.extend(retained)
            caps.extend(dead)
        row, error = integer_weights(shares)
        if error is not None:
            approximations.append(
                WeightApproximation(
                    (
                        "controller",
                        set_name,
                        topology.node_names[t],
                        "router",
                        topology.node_names[router],
                    ),
                    error,
                )
            )
        for edge, weight in zip(members[router], row, strict=True):
            weights[edge] = weight
        rows[router] = [
            (e, w) for e, w in zip(members[router], row, strict=True) if w > 0
        ]
    holes = None
    if dropped:
        assert nominal is not None
        dag = _continue(graph, nominal, dag, dropped, members, rows, weights, t)
        holes = graph.eligibility(excluded_edges=dropped)
    encoding = encode(topology, members, set(order), rows, weights)
    table = DestinationTable(
        t,
        dag,
        tuple(weights),
        encoding,
        tuple(order),
        tuple(approximations),
        dropped=tuple(sorted(dropped)),
        dead_caps=tuple(caps),
        holes=holes,
    )
    if nominal is not None:
        _check_encoding(topology, setup, table, members, context)
    return table, members


def _continue(graph, nominal, dag, dropped, members, rows, weights, t):
    """Lead each dropped member to t: nominal rows at routers with no row of their own.

    The members' traffic is dropped on them; the walk keeps them in the
    program. A router with rows keeps them, so live traffic is unchanged.
    """
    sources, targets = graph.edge_sources(), graph.edge_destinations()
    nominal_rows: dict[int, list[int]] = {}
    for edge in sorted(int(e) for e in nominal.dag.via_edges()):
        nominal_rows.setdefault(int(sources[edge]), []).append(edge)
    edges = {int(e) for e in dag.via_edges()} | set(dropped)
    pending = [int(targets[e]) for e in dropped]
    while pending:
        node = pending.pop()
        if node == t or node in members:
            continue
        members[node] = nominal_rows.get(node, [])
        rows[node] = [(e, nominal.weights[e]) for e in members[node]]
        for edge in members[node]:
            weights[edge] = nominal.weights[edge]
            edges.add(edge)
            pending.append(int(targets[edge]))
    return dag_from_edges(graph, edges)


def _check_encoding(topology, setup, table, members, context):
    """Refuse a failure table whose native program splits differently from its rows.

    The reference is each programmed router's finalized integer row, a
    dropped member delivering nothing; native preparation's pruning of the
    encoded program must leave every member's delivered fraction unchanged.
    Live members carry something alone, so only a dead group's member can
    make them differ.
    """
    graph, t = topology.graph, table.destination
    targets = graph.edge_destinations()
    edges = [int(e) for e in table.dag.via_edges()]
    native = effective_rows(topology, edges, [t], table.encoding, table.weights)
    dropped = set(table.dropped)
    for router in table.programmed:
        total = sum(table.weights[e] for e in members[router])
        effective = dict(native.get(router, ()))
        for edge in members[router]:
            reference = 0 if edge in dropped else Fraction(table.weights[edge], total)
            encoded = Fraction(0)
            if edge in effective and edge not in dropped:
                start = {int(targets[edge]): 1}
                _, held, _ = propagate(graph, native, start, reached_only=True)
                encoded = held[t] * effective[edge] / sum(effective.values())
            if encoded != reference:
                # Name the dead group whose retained member native pruning removed.
                name, (_, tree, _) = topology.node_names[router], setup.trees[router]
                pruned = {
                    topology.edge_refs[e]
                    for e in members[router]
                    if e in dropped and e not in effective
                }
                dead = [
                    c.group
                    for c in table.dead_caps
                    if c.router == topology._public_nodes[router]
                ]
                group = next(
                    (g for g in dead if pruned & set(_leaves(tree.groups[g].children))),
                    dead[0],
                )
                raise InputError(
                    ("forwarding_groups", setup.trees[router][0], "groups", group),
                    f"forwarding_groups.{setup.trees[router][0]}.groups[{group}]: "
                    f"{context}: toward {topology.node_names[t]}, router {name} "
                    "forwards this dead group's share differently from its fixed cap",
                    tree.groups[group],
                )


def _reached(graph, start, out) -> set[int]:
    """The routers reached from ``start`` along the edges ``out`` gives each router."""
    targets = graph.edge_destinations()
    reached, pending = set(start), list(start)
    while pending:
        for edge in out(pending.pop()):
            head = int(targets[edge])
            if head not in reached:
                reached.add(head)
                pending.append(head)
    return reached


def _all_routers(
    topology, set_name, t, dag, members, rows, weights, leaves
) -> DestinationTable:
    """Every router on the sources' walks, from one native flow in demand proportions.

    Each source weighs its leaves' exact nominal amounts, a multi-source
    leaf divided over its sources that reach t; the native weighted solve
    over the DAG apportions whole units by those weights, and its edge flows
    are the table. Native endpoints are the leaves' own sources. Source
    weights that reach 2^62 are apportioned like router weights; the entry
    names the source with the largest relative error, earlier source on ties.
    """
    graph = topology.graph
    nominal: dict[int, Fraction] = {
        s: Fraction(0) for sources, _ in leaves for s in sources
    }
    for sources, amount in leaves:
        roster = [s for s in sources if s in members]
        for source in roster:
            nominal[source] += amount / len(roster)
    order = sorted(nominal)
    held, errors = apportioned([nominal[s] for s in order])
    approximations = []
    if errors:
        worst = max(errors, key=lambda i: (errors[i], -i))
        approximations.append(
            WeightApproximation(
                (
                    "controller",
                    set_name,
                    topology.node_names[t],
                    "source",
                    topology.node_names[order[worst]],
                ),
                errors[worst],
            )
        )
    vector = [0] * graph.num_nodes()
    for source, weight in zip(order, held, strict=True):
        vector[source] = weight
    config = ngc.FlowPolicyConfig(
        routing=ngc.CentralizedTE(
            source_allocation=ngc.SourceAllocation.WEIGHTED,
            source_weights=vector,
            support=dag,
        )
    )
    result = ngc.evaluate_demand(
        graph,
        order,
        [t],
        ngc.EvaluationOptions(config, outputs=ngc.OutputOptions(edge_flows=True)),
    )
    flows = result.edge_flows
    assert flows is not None
    reached = _reached(graph, order, lambda router: members.get(router, ()))
    programmed = sorted(r for r in reached if r in members)
    for router in programmed:
        for edge in members[router]:
            weights[edge] = int(flows[edge])
        rows[router] = [(e, weights[e]) for e in members[router] if weights[e] > 0]
    encoding = encode(topology, members, set(programmed), rows, weights)
    return DestinationTable(
        t,
        dag,
        tuple(weights),
        encoding,
        tuple(programmed),
        tuple(approximations),
        tuple(
            (source, nominal[source], weight)
            for source, weight in zip(order, held, strict=True)
        ),
    )


def encode(topology, members, programmed, rows, weights) -> ngc.RouteAllocation:
    """EQUAL when every programmed row that receives traffic is equal and positive.

    Otherwise WEIGHTED, which prunes zero-capacity members and dead branches.
    Zero-alone members carry weight 0 and a root group with no live member is
    refused, so no router that receives traffic keeps a member WEIGHTED prunes.
    """
    graph = topology.graph
    capacity = graph.edge_capacity_units()
    reached = _reached(
        graph,
        programmed,
        lambda router: (e for e, _ in rows.get(router, ()) if capacity[e] > 0),
    )
    if all(
        len({weights[e] for e in members[r]}) == 1 and weights[members[r][0]] > 0
        for r in reached
        if r in programmed and r in members
    ):
        return ngc.RouteAllocation.EQUAL
    return ngc.RouteAllocation.WEIGHTED


def table_report(topology: _Topology, table: DestinationTable, members) -> TableReport:
    """The table by name; ``members`` are its DAG's members by router."""
    return TableReport(
        topology.node_names[table.destination],
        tuple(
            ProgrammedRouter(
                topology.node_names[router],
                tuple(
                    MemberWeight(
                        cast(DirectedLink, topology.edge_refs[e]),
                        table.weights[e],
                    )
                    for e in members[router]
                ),
            )
            for router in sorted(table.programmed)
        ),
        None
        if table.source_weights is None
        else tuple(
            SourceWeight(topology.node_names[source], nominal, weight)
            for source, nominal, weight in table.source_weights
        ),
    )


def effective_rows(topology, edges, destinations, allocation, weights):
    """Native preparation's split rows over a set of DAG edges.

    Native W prunes zero-capacity members even for positive EXPLICIT weights,
    then removes branches with no effective continuation to a destination;
    EQUAL keeps every member. Returns each router's members in EdgeId order,
    with their weights (1 for EQUAL).
    """
    graph = topology.graph
    sources, targets = graph.edge_sources(), graph.edge_destinations()
    capacities = graph.edge_capacity_units()
    effective_edges = {
        edge
        for edge in edges
        if int(sources[edge]) not in destinations
        and (
            allocation == ngc.RouteAllocation.EQUAL
            or (capacities[edge] > 0 and weights[edge] > 0)
        )
    }
    parents = [[] for _ in range(graph.num_nodes())]
    for edge in effective_edges:
        parents[int(targets[edge])].append(int(sources[edge]))
    reachable = set(destinations)
    pending = list(destinations)
    while pending:
        for source in parents[pending.pop()]:
            if source not in reachable:
                reachable.add(source)
                pending.append(source)
    rows: dict[int, list[tuple[int, int]]] = {}
    for edge in sorted(effective_edges):
        if int(targets[edge]) in reachable:
            share = 1 if allocation == ngc.RouteAllocation.EQUAL else int(weights[edge])
            rows.setdefault(int(sources[edge]), []).append((edge, share))
    return rows


def propagate(graph, rows, injections, *, reached_only=False):
    """Exact rational propagation of injected amounts through split rows.

    ``rows`` maps a router to its members (EdgeId, positive weight); a router
    splits what it holds in proportion to the weights. Returns the nodes in
    processing order (with ``reached_only``, only those the injections reach),
    the amount each node holds and the amount on each edge. Amounts at a node
    without a row stay there (a destination, or a loss).
    """
    targets = graph.edge_destinations()
    indegree = [0] * graph.num_nodes()
    if reached_only:
        nodes, pending = set(injections), list(injections)
        while pending:
            for edge, _ in rows.get(pending.pop(), ()):
                target = int(targets[edge])
                indegree[target] += 1
                if target not in nodes:
                    nodes.add(target)
                    pending.append(target)
    else:
        nodes = range(graph.num_nodes())
        for members in rows.values():
            for edge, _ in members:
                indegree[int(targets[edge])] += 1
    ready = deque(node for node in sorted(nodes) if indegree[node] == 0)
    incoming: list[Fraction | int] = [0] * len(indegree)
    for node, amount in injections.items():
        incoming[node] += Fraction(amount)
    order, load = [], {}
    while ready:
        node = ready.popleft()
        order.append(node)
        members = rows.get(node, ())
        if incoming[node] > 0 and members:
            denominator = sum(weight for _, weight in members)
            for edge, weight in members:
                share = incoming[node] * weight / denominator
                load[edge] = load.get(edge, 0) + share
                incoming[int(targets[edge])] += share
        for edge, _ in members:
            target = int(targets[edge])
            indegree[target] -= 1
            if indegree[target] == 0:
                ready.append(target)
    return order, incoming, load
