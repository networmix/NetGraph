"""Find the routers that BGP leaves without a route because of their own AS number."""

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass

import netlab_model as nm
import numpy as np
from netlab_sim.bgp import Path, select

from ngraph.analysis.cases import Case
from ngraph.frontend._bgp import Wiring, _Routes, _Unsettled
from ngraph.frontend._placement_reader import state_case
from ngraph.model._typed_network import DirectedLink


@dataclass(frozen=True, slots=True)
class RefusedRoute:
    """A rejected BGP announcement that helps explain a missing route to a demand's destination.

    The route represents one router and destination. The rejection occurs because the
    AS path contains the router's own ASN more times than `allowas_in` allows.
    """

    node: str
    neighbour: str
    """The router that announced the route."""
    destination: str
    as_path: tuple[int, ...]
    asn: int
    """The AS number of the router, which the path has `occurrences` times."""
    occurrences: int
    allowas_in: int
    state: nm.PlanState
    """The planned work that goes on, if any. Nothing has failed."""
    others: int
    """How many more pairs of a router and a destination have this number and limit."""


_Refusals = dict[tuple[int, int], tuple[int, Path]]
"""By router and destination, the peer and the best route that the router refused."""


class _Settled:
    """The routes of one domain in one maintenance state, without a failure."""

    def __init__(self, wiring, state, work):
        self.wiring = wiring
        network = wiring.request.network
        nodes = {row: i for i, row in enumerate(self.wiring.nodes)}
        links = {row: i for i, row in enumerate(self.wiring.links)}
        out = Case(
            nodes=tuple(nodes[row] for row in work.nodes if row in nodes),
            links=tuple(links[row] for row in work.links if row in links),
            edges=tuple(
                DirectedLink(links[link], nodes[sender])
                for link, sender in work.edges
                if link in links
            ),
        )
        case = state_case(state, nodes, links, out)
        able = np.stack(
            [
                np.fromiter((value > 0 for value in side.values()), np.int64)
                for side in (network.capacity.from_a, network.capacity.from_b)
            ],
            axis=1,
        )
        able[list(case.links)] = 0
        for edge in case.edges:
            a = int(network.a[edge.link])
            able[edge.link, 0 if self.wiring.nodes[edge.from_] == a else 1] = 0
        down = {self.wiring.nodes[i] for i in case.nodes}
        for i, ends in enumerate(zip(network.a, network.b, strict=True)):
            if not down.isdisjoint(map(int, ends)):
                able[i] = 0
        self.routes = _Routes(self.wiring, case, able, state)
        self.state = state
        self.seen: set[tuple[int, int, bool]] = set()
        self.heard: dict[int, dict] = {}
        self.known: dict[tuple[int, int, bool], tuple] = {}
        plan = self.wiring.plan
        inside = set(plan.igp_links)
        routers = {n for i, *ends in self.wiring.wires if i in inside for n in ends[:2]}
        gone = {*state.exclude.nodes, *work.nodes}
        self.links = {*state.exclude.links, *work.links}
        self.links.update(link for link, _ in (*state.exclude.edges, *work.edges))
        prepends = {node for node, _ in state.as_path_prepend}
        self.speakers = gone | prepends
        self.sent = {(node, link) for link, node, _ in state.link_as_path_prepend}
        costs = gone | {node for node, _ in state.prefix_metric}
        self.igp_changes = bool(
            state.metric
            or state.last_resort != nm.PlanState().last_resort
            or self.links & inside
            or costs & routers
        )

    def leaves_as_is(self, base, target):
        """Whether all routers keep the routes to a target that they have without work.

        Without a change of an IGP, work only lengthens or takes away paths. What no router
        chose without it is then not chosen, and every choice stays.
        """
        if self.igp_changes:
            return False
        base.routes.branches(target, target, True)
        return not any(
            peer in self.speakers or link in self.links or (peer, link) in self.sent
            for keys in base.routes.routes[target].values()
            for peer, link in keys
        )

    def refusals(self, flow):
        """The refused routes that leave a flow without a way, each with its router."""
        if flow not in self.known:
            source, target, mesh = flow
            try:
                ends = tuple(self.ends(source, target, mesh))
            except _Unsettled:
                ends = ()
            self.known[flow] = tuple(
                one for end in ends for one in self.refused(end, target)
            )
        return self.known[flow]

    def ends(self, source, target, mesh):
        """The routers other than the target at which traffic to it comes to an end."""
        pending, met = [source], {source}
        while pending:
            node = pending.pop()
            ways = self.routes.branches(node, target, mesh)
            if not ways:
                yield node
            for peer, _, _ in ways:
                if peer != target and peer not in met:
                    met.add(peer)
                    pending.append(peer)

    def refused(self, node: int, target: int) -> Iterator[tuple[int, tuple[int, Path]]]:
        """Say which routers refused a route that would have reached a node without one.

        Yield each with the best route that it refused and the peer that announced it.
        """
        if target not in self.heard:
            self.heard[target] = self.routes.heard(target)
        plan, routes = self.wiring.plan, self.routes
        # Over iBGP a router passes on only what it got from another AS.
        pending, met = deque([(node, False)]), {(node, False)}
        while pending:
            node, passes_on = pending.popleft()
            asn, limit = plan.asn[node], plan.allowas_in[node]
            offers = [
                (peer, path, 0)
                for (peer, wire), path in sorted(self.heard[target][node].items())
                if not passes_on or wire >= 0
            ]
            if offers:
                most = max(path.as_path.count(asn) for _, path, _ in offers)
                if most > limit:
                    yield node, select(offers, asn, plan.drain_asn, False, most)[0]
                continue
            peers = [
                (peer, False)
                for peer, _ in routes.external.get(node, ())
                if peer not in plan.own_only
            ]
            if not passes_on:
                peers += [(peer, True) for peer in routes.internal.get(node, ())]
            for peer in dict.fromkeys(peers):
                # A peer with a route has announced it, or its policy keeps it back.
                if peer not in met and not routes.branches(peer[0], target, True):
                    met.add(peer)
                    pending.append(peer)


def _states(request, resolver):
    """Each state of the works without a failure, with what is down in it.

    A question about time has the network without work, and each work alone in each of its
    phases. Which works go on together depends on the run.
    """
    if request.time is None:
        for study in {study.state: study for study in request.studies}.values():
            cases = study.cases
            nodes, links = (
                tuple(map(int, relation.targets_at(0)))
                for relation in (cases.nodes, cases.links)
            )
            edges = cases.edges[0] if cases.edges else ()
            state = request.states[study.state]
            yield state, nm.CaseRows(nodes=nodes, links=links, edges=edges)
        return
    yield nm.PlanState(), nm.CaseRows()
    for task in (task for plan in request.time.maintenance for task in plan.tasks):
        first = {phase.drain: i for i, phase in reversed([*enumerate(task.phases)])}
        for i in sorted(first.values()):
            case = resolver.resolve((), tasks=((task, i),))
            yield case.drains, case.failures


def _flows(request):
    """The source and the destination of each flow, and whether a mesh takes it."""
    demands = request.demands
    offers = [most for _, most in request.offer_range()]
    for i, (tree, position) in enumerate(
        zip(request.demand_trees, demands.forwarding, strict=True)
    ):
        # A demand that varies over time can offer nothing at the start and more later.
        later = demands.profiles and demands.scale[i] and demands.rate.value_at(i)
        if not (offers[i] or later):
            continue
        mesh = request.forwarding_models[position].mesh is not None
        pending = [tree]
        while pending:
            one = pending.pop()
            if not isinstance(one, nm.DemandFlow):
                pending.extend(getattr(one, "children", ()))
            elif len(one.sources) == len(one.targets) == 1:
                yield one.sources[0], one.targets[0], mesh


def refused_routes(model: nm.Model) -> tuple[RefusedRoute, ...]:
    """Find representative BGP route rejections, grouped by ASN and `allowas_in` limit.

    Check questions that `netlab_model.ask` can bind without other answers. This
    skips placements that depend on a `max_scale` answer. For a static question,
    check each maintenance state without failures. For a time question, check the
    network without maintenance and each task individually in its distinct drain
    states.
    """
    names = model.questions.addresses
    divided = bool(nm.divided_systems(model))
    if not divided:
        # A path with the number of a router has passed a router of its AS. If the AS is
        # in one part, that router tells all of it a route without the number. Only work
        # can divide it.
        works = model.questions.get_column("maintenance")
        if works is None:
            return ()
        stated = works.state == nm.State.STATED
        names = [name for name, asks in zip(names, stated, strict=True) if asks]
    resolver = nm.TimeCaseResolver(model)
    wirings: dict[object, Wiring] = {}
    states: dict[object, _Settled] = {}
    found: dict[tuple[int, int], tuple[_Settled, _Refusals]] = {}
    for name in names:
        try:
            request = nm.ask(model, name)
        except (nm.Refused, ValueError):
            continue
        plan = request.bgp
        if plan is None:
            continue
        options = tuple(sorted(plan.forwarding.options.items(), key=str))
        if (plan.domain, options) not in wirings:
            wirings[plan.domain, options] = Wiring(request)
        wiring = wirings[plan.domain, options]
        flows = dict.fromkeys(_flows(request))
        for state, work in _states(request, resolver):
            if not (
                divided
                or state.exclude != nm.PlanState().exclude
                or work != nm.CaseRows()
            ):
                continue
            key = plan.domain, options, state, work
            if key not in states:
                states[key] = _Settled(wiring, state, work)
            here = states[key]
            key = plan.domain, options, nm.PlanState(), nm.CaseRows()
            if key not in states:
                states[key] = _Settled(wiring, *key[2:])
            base = states[key]
            kept: dict[int, bool] = {}
            for flow in flows:
                source, target, _ = flow
                if flow in here.seen or here.routes.down & {source, target}:
                    continue
                here.seen.add(flow)
                if here is not base:
                    if target not in kept:
                        kept[target] = here.leaves_as_is(base, target)
                    if kept[target] and not base.refusals(flow):
                        continue
                for node, route in here.refusals(flow):
                    cause = plan.asn[node], plan.allowas_in[node]
                    first, pairs = found.setdefault(cause, (here, {}))
                    if first is here:
                        pairs.setdefault((node, target), route)
    names = model.nodes.addresses
    routes = []
    for (asn, limit), (here, pairs) in found.items():
        (node, target), (peer, path) = next(iter(pairs.items()))
        routes.append(
            RefusedRoute(
                names[node],
                names[peer],
                names[target],
                path.as_path,
                asn,
                path.as_path.count(asn),
                limit,
                here.state,
                len(pairs) - 1,
            )
        )
    return tuple(routes)
