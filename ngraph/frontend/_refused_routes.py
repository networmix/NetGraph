"""Find the routers that BGP leaves without a route because of their own AS number."""

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass

import netlab_model as nm
import numpy as np
from netlab_sim.bgp import Path, select

from ngraph.frontend._bgp import Wiring, _Routes, _Unsettled
from ngraph.frontend._placement_reader import BgpCase, state_case


@dataclass(frozen=True, slots=True)
class RefusedRoute:
    """A router that has no route to a destination of a demand, as it refused what it heard.

    Traffic comes to it, or would have come if it had the route. The best of the routes that
    it refused stands for all of them.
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

    def __init__(self, request, number):
        self.wiring = Wiring(request)
        network, state = request.network, request.states[number]
        nodes = {row: i for i, row in enumerate(self.wiring.nodes)}
        case = state_case(
            state, nodes, {row: i for i, row in enumerate(self.wiring.links)}
        )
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
        self.routes = _Routes(self.wiring, BgpCase(**vars(case), state=number), able)
        self.state = state
        self.seen: set[tuple[int, int, bool]] = set()
        self.heard: dict[int, dict] = {}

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


def _flows(request):
    """The source and the destination of each flow, and whether a mesh takes it."""
    demands = request.demands
    for tree, position in zip(request.demand_trees, demands.forwarding, strict=True):
        mesh = request.forwarding_models[position].mesh is not None
        pending = [tree]
        while pending:
            one = pending.pop()
            if not isinstance(one, nm.DemandFlow):
                pending.extend(getattr(one, "children", ()))
            elif len(one.sources) == len(one.targets) == 1:
                yield one.sources[0], one.targets[0], mesh


def refused_routes(model: nm.Model) -> tuple[RefusedRoute, ...]:
    """One route for each AS number and limit that leave a demand without a way.

    This reads the questions over BGP with nothing failed, those of a maintenance state in
    that state. A question that the model cannot ask yet is left out.
    """
    states: dict[object, _Settled] = {}
    found: dict[tuple[int, int], tuple[_Settled, _Refusals]] = {}
    for name in model.questions.addresses:
        try:
            request = nm.ask(model, name)
        except (nm.Refused, ValueError):
            continue
        plan = request.bgp
        if plan is None:
            continue
        repeated = len(set(plan.part.values())) > len(set(plan.asn.values()))
        for number in dict.fromkeys(study.state for study in request.studies):
            state = request.states[number]
            # A path with the number of a router has passed a router of its AS. If the AS
            # is in one part, that router tells all of it a route without the number.
            if not (repeated or state.exclude != nm.PlanState().exclude):
                continue
            options = tuple(sorted(plan.forwarding.options.items(), key=str))
            key = plan.domain, options, state
            if key not in states:
                states[key] = _Settled(request, number)
            here = states[key]
            for flow in _flows(request):
                source, target, mesh = flow
                if flow in here.seen or here.routes.down & {source, target}:
                    continue
                here.seen.add(flow)
                try:
                    ends = tuple(here.ends(source, target, mesh))
                except _Unsettled:
                    continue
                refusals = (one for end in ends for one in here.refused(end, target))
                for node, route in refusals:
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
