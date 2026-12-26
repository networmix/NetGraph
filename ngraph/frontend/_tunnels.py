"""Place the tunnels of a controller on the topology it sees."""

from collections.abc import Sequence

from netlab_model import Request, TopologyEdge, Tunnel, TunnelOffer

from ngraph._errors import InputError
from ngraph.analysis.cases import Case
from ngraph.analysis.flow_results import Outputs, Unavailable
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.preparation import _prepare_columns
from ngraph.analysis.units import UnitsSettings
from ngraph.frontend._bridge import _columns, _forwarding, _placement_failure_error
from ngraph.model._typed_network import DirectedLink
from ngraph.model.demand import Demand, Flow


def place_tunnels(
    request: Request, topology: Sequence[TopologyEdge], offers: Sequence[TunnelOffer]
) -> tuple[Tunnel, ...]:
    """Compute the tunnels of a controller for all offers together.

    The result is that of a placement question on ``topology``, which holds the
    directions that the controller knows, with their metrics and capacities. As in
    an IGP, a link counts only if both of its directions are known. An offer of zero
    gets tunnels too, and an offer whose tail cannot be reached gets none. Tunnels
    of one offer that take the same path are returned as one with their total weight.
    """
    cols = request.network
    names = dict(
        zip(cols.leaves.tolist(), request.model.nodes.address(cols.leaves), strict=True)
    )
    nodes = {row: i for i, row in enumerate(names)}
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
    if not demands:
        return ()
    query = PlacementQuery(demands="tunnels")
    try:
        prepared = _prepare_columns(
            _columns(request, names, delay=False, edges=edges),
            UnitsSettings(
                resolution=cols.units.resolution, precision=cols.units.precision
            ),
            {"tunnels": demands},
            (query,),
            question="tunnels",
        )
        answer = query.run(
            prepared,
            cases=(Case(links=unknown),),
            outputs=Outputs(forwarding=True),
            workers=1,
        )
    except InputError as error:
        raise _placement_failure_error(request, error) from error
    forwarding = answer.outputs.forwarding
    assert forwarding is not None
    placed = forwarding[0]
    if isinstance(placed, Unavailable):
        raise InputError(
            ("topology",),
            f"the placement of the controller's tunnels did not finish: {placed.reason}",
            tuple(topology),
        )
    # The placement rows and programs share priority order. The offers keep
    # the caller's order, so look up each program by the demand made for it.
    programs = {
        row.demand: program
        for row, program in zip(placed.rows, placed.programs, strict=True)
    }
    tunnels = []
    for offer, demand in zip(offers, demands, strict=True):
        weights: dict[tuple[int, ...], int] = {}
        for tunnel in programs[demand.id].tunnels:
            if tunnel.hops:
                path = tuple(
                    int(cols.link_rows[hop.link])
                    for hop in tunnel.hops
                    if isinstance(hop, DirectedLink)
                )
                weights[path] = weights.get(path, 0) + tunnel.weight
        tunnels += [
            Tunnel(offer.mesh, offer.head, offer.tail, path, weight)
            for path, weight in weights.items()
        ]
    return tuple(tunnels)
