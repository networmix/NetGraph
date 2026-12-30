"""Place the tunnels of a controller on the topology it sees."""

from collections.abc import Sequence

from netlab_model import Request, TopologyEdge, Tunnel, TunnelOffer

from ngraph._errors import InputError
from ngraph.analysis.units import UnitsSettings
from ngraph.frontend._bridge import _columns, _forwarding, _placement_failure_error
from ngraph.frontend._controller import _paths, _programs
from ngraph.model._typed_network import DirectedLink
from ngraph.model.demand import Demand, Flow


def place_tunnels(
    request: Request,
    topology: Sequence[TopologyEdge],
    offers: Sequence[TunnelOffer],
) -> tuple[Tunnel, ...]:
    """Compute the tunnels of a controller for all offers together.

    `topology` holds the directions the controller knows, with their metrics,
    capacities and loads. For each priority, the controller plans on the capacity
    left after accounting for the planned bandwidth of earlier meshes and the
    measured load of earlier traffic outside the meshes.

    A link counts only if both of its directions are known. An offer whose tail
    is unreachable produces no tunnel. An offer of zero can still produce tunnels
    if its tail is reachable. Each NetLab-Model `Tunnel` groups the LSPs of one
    offer that take the same path and lists their numbers in `lsps`.
    """
    cols = request.network
    names = dict(
        zip(cols.leaves.tolist(), request.model.nodes.address(cols.leaves), strict=True)
    )
    rows = list(names)
    nodes = {row: i for i, row in enumerate(rows)}
    links = {row: i for i, row in enumerate(cols.link_rows.tolist())}
    edges = {(edge.link, edge.from_): edge for edge in topology}
    unknown = tuple(
        links[link]
        for link, a, b in zip(
            cols.link_rows.tolist(), cols.a.tolist(), cols.b.tolist(), strict=True
        )
        if (link, a) not in edges or (link, b) not in edges
    )
    policies, priorities = {}, {}
    for selected, priority in zip(
        request.demands.forwarding, request.demands.priority.values(), strict=True
    ):
        model = request.forwarding_models[selected]
        if model.mesh is not None and model.mesh not in policies:
            assert model.domain is not None
            (domain,) = request.model.domains.address((model.domain,))
            policies[model.mesh] = _forwarding(
                model, nodes, links, f"{domain}/{model.mesh}", domain, laid=True
            )
            priorities[model.mesh] = 0 if priority is None else int(priority)
    if not offers:
        return ()
    demands = [
        Demand(
            f"{offer.mesh}[{names[offer.head]}->{names[offer.tail]}]",
            offer.rate,
            Flow((nodes[offer.head],), (nodes[offer.tail],)),
            policies[offer.mesh],
            priorities[offer.mesh],
        )
        for offer in offers
    ]
    try:
        programs = _programs(
            _columns(request, names, delay=False, edges=edges),
            UnitsSettings(
                resolution=cols.units.resolution, precision=cols.units.precision
            ),
            demands,
            unknown,
            {
                DirectedLink(links[edge.link], nodes[edge.from_]): edge.loads
                for edge in topology
                if edge.loads
            },
        )
    except InputError as error:
        raise _placement_failure_error(request, error) from error
    tunnels = []
    for offer, program in zip(offers, programs, strict=True):
        numbers: dict[tuple[int, ...], list[int]] = {}
        for number, path in _paths(program):
            numbers.setdefault(path, []).append(number)
        for path, lsps in numbers.items():
            tunnels.append(
                Tunnel(
                    offer.mesh,
                    offer.head,
                    offer.tail,
                    tuple(int(cols.link_rows[i]) for i in path),
                    tuple(lsps),
                )
            )
    return tuple(tunnels)
