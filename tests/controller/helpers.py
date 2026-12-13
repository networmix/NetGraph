"""Small controller scenarios and oracles that share no code with the controller.

The oracles recompute what the controller and native forwarding must give,
from the stated rules alone: fluid columns by recursion, progressive filling
event by event over dense loads, and integer no-drop forwarding by highest
averages.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from fractions import Fraction
from itertools import product
from re import match

import netgraph_core as ngc

from ngraph import (
    Case,
    ControllerGroup,
    DirectedLink,
    Flow,
    ForwardingGroup,
    ForwardingModel,
    Outputs,
    ShortestPaths,
    WCMPController,
)
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand, Split, Unplaced
from tests.forwarding_inputs import declared
from tests.prepared import direction_name, link_columns, prepare, prepare_network

WCMP = ForwardingModel(ShortestPaths(allocation="weighted"))


def network(links):
    """Build typed columns in a stable order from named test data."""
    names = sorted({u for u, v, *_ in links} | {v for u, v, *_ in links})
    indices = {n: i for i, n in enumerate(names)}
    rows = sorted(links, key=lambda row: row[:2])
    return Network(
        names,
        *link_columns(
            [
                (indices[u], indices[v], cap, cost[0] if cost else 1)
                for u, v, cap, *cost in rows
            ]
        ),
    )


def labels(network):
    seen = {}
    result = []
    names = network.node_names
    for u, v in zip(network.link_source, network.link_target, strict=True):
        a, b = names[u], names[v]
        number = seen.get((a, b), 0)
        seen[a, b] = number + 1
        result.append(f"{a}|{b}|{number}")
    return tuple(result)


def physical_case(prepared, *, links=(), nodes=()):
    return Case(
        links=tuple(labels(prepared.network).index(name) for name in links),
        nodes=tuple(prepared._topology.node_id_by_name[name] for name in nodes),
    )


@dataclass(frozen=True)
class DemandFixture:
    source: str
    target: str
    amount: object
    forwarding: object
    id: str
    priority: int
    mode: str


def demand(source, target, volume, policy=WCMP, *, id="", priority=0, mode="combine"):
    return DemandFixture(source, target, volume, policy, id, priority, mode)


def plain_network(links, demands, q="auto"):
    net = network(links)
    return prepare(
        net, demands={"d": demand_records(net, "d", demands)}, units=UnitsSettings(q)
    )


def select_indices(network, pattern):
    return tuple(i for i, name in enumerate(network.node_names) if match(pattern, name))


def demand_records(network, name, values):
    out = []
    for index, value in enumerate(values):
        if isinstance(value, Demand):
            out.append(value)
            continue
        sources = select_indices(network, value.source)
        targets = select_indices(network, value.target)
        if not sources or not targets:
            tree = Unplaced("empty_selection")
        elif value.mode == "pairwise":
            children = tuple(
                Flow((a,), (b,)) for a, b in product(sources, targets) if a != b
            )
            tree = Split(children) if children else Unplaced("self_pair")
        else:
            tree = Flow(
                sources,
                targets,
            )
        out.append(
            Demand(
                value.id or f"{name}|{index}",
                value.amount,
                tree,
                forwarding=declared(value.forwarding),
                priority=value.priority,
            )
        )
    return tuple(out)


@dataclass(frozen=True)
class ControllerFixture:
    network: Network
    demands: dict
    units: UnitsSettings
    controller: WCMPController
    excluded_nodes: tuple = ()
    excluded_links: tuple = ()

    def prepare(self, *, queries=()):
        return prepare_network(
            self.network,
            excluded_nodes=self.excluded_nodes,
            excluded_links=self.excluded_links,
            units=self.units,
            demands={
                name: tuple(
                    replace(demand, forwarding=ForwardingModel(self.controller))
                    if demand.forwarding == WCMP
                    else demand
                    for demand in members
                )
                for name, members in self.demands.items()
            },
            queries=queries,
        )


def controller_inputs(
    links,
    domain,
    edge,
    demands,
    *,
    scope="next_hop",
    trees=None,
    q=1,
    disabled_links=(),
    disabled_nodes=(),
    sets=None,
    precision=0.001,
):
    physical = network(links)
    named = {"d": demands, **(sets or {})}
    return ControllerFixture(
        physical,
        {
            name: demand_records(physical, name, values)
            for name, values in named.items()
        },
        UnitsSettings(q, precision=precision),
        controller_config(physical, domain, edge, scope, trees or {}),
        tuple(
            i for i, name in enumerate(physical.node_names) if name in disabled_nodes
        ),
        tuple(i for i, name in enumerate(labels(physical)) if name in disabled_links),
    )


def controller_config(network, domain, edge, scope, trees):
    by_name = {name: i for i, name in enumerate(network.node_names)}
    by_link = {label: i for i, label in enumerate(labels(network))}

    def child(item):
        share, value = item
        if isinstance(value, str):
            link = by_link.get(value, len(by_link))
            sender = int(network.link_source[link]) if link < len(by_link) else 0
            return ControllerGroup(share, DirectedLink(link, sender))
        return ControllerGroup(share, children=tuple(child(c) for c in value))

    groups = {}
    for name, value in trees.items():
        if isinstance(value, ForwardingGroup):
            groups[name] = value
        else:
            router, roots = value
            groups[name] = ForwardingGroup(
                by_name.get(router, len(by_name)),
                tuple(
                    ControllerGroup(
                        share=share, children=tuple(child(c) for c in children)
                    )
                    for share, children in roots
                ),
            )
    return WCMPController(
        scope,
        select_indices(network, domain),
        select_indices(network, edge),
        tuple(groups.values()),
    )


def prepared(*args, **kwargs):
    return controller_inputs(*args, **kwargs).prepare()


def tree(router, *groups):
    """Describe root shares and edge names in test data."""
    return router, groups


def table(prep, destination, set_name="d"):
    return dict(prep.rosters[set_name]._destination_tables)[destination]


def dag_edges(prep, destination, set_name="d"):
    """The table's DAG as sorted 'source->target' names, one entry per edge."""
    topology = prep._topology
    graph = topology.graph
    sources, targets = graph.edge_sources(), graph.edge_destinations()
    return sorted(
        f"{topology.node_names[int(sources[e])]}->{topology.node_names[int(targets[e])]}"
        for e in table(prep, destination, set_name).dag.via_edges()
    )


def row(prep, destination, router, set_name="d"):
    """A router's reported members: [(link, direction, weight)]."""
    for programmed in prep.rosters[set_name].controller_tables:
        if programmed.destination != destination:
            continue
        for item in programmed.programmed:
            if item.router == router:
                wire_names = labels(prep.network)
                return [
                    (
                        wire_names[m.edge.link],
                        direction_name(prep.network, m.edge),
                        m.weight,
                    )
                    for m in item.members
                ]
    return None


def delivered(prep, set_name="d", scale=1.0, outputs=None):
    """Delivered units of each placed demand, by id."""
    flags = (
        Outputs()
        if outputs is None
        else Outputs(
            edge_flows=outputs.edge_flows,
            by_source=outputs.by_source,
            residual=outputs.residual,
            min_cut=outputs.min_cut,
            saturated_boundary_edges=outputs.saturated_boundary_edges,
            edge_reservations=outputs.edge_reservations,
            forwarding=outputs.program,
        )
    )
    analysis = PlacementQuery(set_name, scale=scale).run(prep, workers=1, outputs=flags)
    rows = prep.rosters[set_name]._demands
    return {
        row.id: int(units)
        for row, units in zip(rows, analysis.delivered[0], strict=True)
    }, analysis


# ---- oracles ----


def fluid_column(rows, heads, capacity, start_edge, t):
    """A unit entering ``start_edge``: the load on every edge, by recursion.

    ``rows`` maps a router to its (EdgeId, weight) members (unprogrammed
    routers: weight 1 on every member); ``heads`` gives each edge's head.
    Returns (column, alone); alone is 0 when the unit meets a zero-capacity
    edge or stops at a router other than t without a positive member.
    """
    column = {start_edge: Fraction(1)}
    stuck = []

    def push(node, amount):
        if node == t:
            return
        out = [(e, w) for e, w in rows.get(node, ()) if w > 0]
        if not out:
            stuck.append(node)
            return
        total = sum(w for _, w in out)
        for e, w in out:
            share = amount * Fraction(w, total)
            column[e] = column.get(e, Fraction(0)) + share
            push(heads[e], share)

    push(heads[start_edge], Fraction(1))
    if stuck or any(capacity[e] == 0 for e in column):
        return column, Fraction(0)
    return column, min(Fraction(capacity[e]) / a for e, a in column.items())


def filling_oracle(columns, capacity):
    """Progressive filling, one event at a time, loads recomputed from scratch."""
    n = len(columns)
    alone = []
    for column in columns:
        if any(capacity[e] == 0 for e in column):
            alone.append(Fraction(0))
        else:
            alone.append(min(Fraction(capacity[e]) / a for e, a in column.items()))
    x = [Fraction(0)] * n
    frozen = [a == 0 for a in alone]
    level = Fraction(0)
    while not all(frozen):
        # The next level at which some edge used by an unfrozen member fills.
        candidates = []
        for e in capacity:
            fixed = sum(x[i] * columns[i].get(e, 0) for i in range(n) if frozen[i])
            moving = sum(
                alone[i] * columns[i].get(e, 0) for i in range(n) if not frozen[i]
            )
            if moving > 0:
                candidates.append((Fraction(capacity[e]) - fixed) / moving)
        level = min(candidates)
        for i in range(n):
            if not frozen[i]:
                x[i] = level * alone[i]
        full = [
            e
            for e in capacity
            if sum(x[i] * columns[i].get(e, 0) for i in range(n)) == capacity[e]
        ]
        for i in range(n):
            if not frozen[i] and any(columns[i].get(e, 0) > 0 for e in full):
                frozen[i] = True
    return x


def highest_averages(x, weights):
    """Highest averages, starting at guaranteed lower quotas, with earlier ties."""
    total = sum(weights)
    if not total:
        return [0] * len(weights)
    # The final divisor is at most total/x, so every floor(x*w/total)
    # seat is guaranteed. Only fewer than len(weights) seats remain to rank.
    a = [x * w // total for w in weights]
    for _ in range(x - sum(a)):
        best = None
        for i, w in enumerate(weights):
            if w and (best is None or w * (a[best] + 1) > weights[best] * (a[i] + 1)):
                best = i
        a[best] += 1
    return a


def lossless_oracle(edges, capacity, source, t, weights=None):
    """The largest no-drop total of one source over a DAG, by integer forwarding.

    ``edges`` are (EdgeId, tail, head) in EdgeId order. ``weights`` None means
    equal splitting over every member (zero-capacity ones included); weights
    given mean weighted splitting after pruning zero-capacity members and
    dead branches, as native WCMP prepares a table.
    """
    members: dict[int, list[int]] = {}
    head = {e: v for e, _, v in edges}
    for e, u, _ in edges:
        members.setdefault(u, []).append(e)
    if weights is not None:
        live = {t}
        changed = True
        while changed:
            changed = False
            for u, out in members.items():
                if u not in live and any(
                    capacity[e] > 0 and weights[e] > 0 and head[e] in live for e in out
                ):
                    live.add(u)
                    changed = True
        effective = {
            u: [
                (e, weights[e])
                for e in out
                if capacity[e] > 0 and weights[e] > 0 and head[e] in live
            ]
            for u, out in members.items()
        }
    else:
        effective = {u: [(e, 1) for e in out] for u, out in members.items()}
    order = []
    seen = set()

    def visit(u):
        if u in seen:
            return
        seen.add(u)
        for e, _ in effective.get(u, ()):
            visit(head[e])
        order.append(u)

    visit(source)
    order.reverse()

    def fits(x):
        held = {source: x}
        for u in order:
            amount = held.get(u, 0)
            if u == t or not amount:
                continue
            out = effective.get(u, [])
            if not out:
                return False
            split = highest_averages(amount, [w for _, w in out])
            for (e, _), units in zip(out, split, strict=True):
                if units > capacity[e]:
                    return False
                held[head[e]] = held.get(head[e], 0) + units
        return True

    lo, hi = 0, sum(capacity.values())
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(mid):
            lo = mid
        else:
            hi = mid - 1
    return lo


def native_graph(edges, q=1.0):
    """A raw native graph of directed (tail, head, capacity) edges."""
    return ngc.Graph(
        1 + max(max(u, v) for u, v, _ in edges),
        [u for u, _, _ in edges],
        [v for _, v, _ in edges],
        [c for _, _, c in edges],
        [1] * len(edges),
        q,
    )
