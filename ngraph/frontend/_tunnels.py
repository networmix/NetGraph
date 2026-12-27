"""Place the tunnels of a controller on the topology it sees."""

from collections import defaultdict
from collections.abc import Sequence
from fractions import Fraction

import numpy as np
from netlab_model import Request, TopologyEdge, Tunnel, TunnelOffer, tunnel_loads
from numpy.typing import NDArray

from ngraph._errors import InputError
from ngraph.analysis.cases import Case
from ngraph.analysis.flow_results import Outputs, Program, Unavailable
from ngraph.analysis.placement import PlacementQuery, _place
from ngraph.analysis.preparation import _prepare_columns
from ngraph.analysis.units import UnitsSettings, required_units
from ngraph.frontend._bridge import _columns, _forwarding, _placement_failure_error
from ngraph.model._typed_network import DirectedLink
from ngraph.model.demand import Demand, Flow


def _tunnels(
    offer: TunnelOffer, program: Program, link_rows: NDArray[np.int64]
) -> list[Tunnel]:
    paths: dict[tuple[int, ...], list[int]] = {}
    for number, lsp in enumerate(program.tunnels):
        if lsp.hops:
            hops = (hop for hop in lsp.hops if isinstance(hop, DirectedLink))
            path = tuple(int(link_rows[hop.link]) for hop in hops)
            paths.setdefault(path, []).append(number)
    return [
        Tunnel(offer.mesh, offer.head, offer.tail, path, tuple(numbers))
        for path, numbers in paths.items()
    ]


def place_tunnels(
    request: Request,
    topology: Sequence[TopologyEdge],
    offers: Sequence[TunnelOffer],
    installed: Sequence[Tunnel],
) -> tuple[Tunnel, ...]:
    """Compute the tunnels of a controller for all offers together.

    The result is that of a placement question on ``topology``, which holds the
    directions that the controller knows, with their metrics, capacities and loads.
    A mesh gets the capacity that traffic of older priorities leaves. For the meshes
    of an older priority that is their measured load if they keep the ``installed``
    tunnels, and otherwise what the offers will put on the new ones.

    As in an IGP, a link counts only if both of its directions are known. An offer of
    zero gets tunnels too, and an offer whose tail cannot be reached gets none. LSPs
    of one offer that take the same path are returned as one tunnel with their numbers.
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
    groups: dict[int, list[TunnelOffer]] = {}
    for offer in offers:
        groups.setdefault(priorities[offer.mesh], []).append(offer)
    if not groups:
        return ()
    demands = {
        priority: [
            Demand(
                f"{offer.mesh}[{names[offer.head]}->{names[offer.tail]}]",
                offer.rate,
                Flow((nodes[offer.head],), (nodes[offer.tail],)),
                policies[offer.mesh],
                priority,
            )
            for offer in group
        ]
        for priority, group in groups.items()
    }
    queries = {
        priority: PlacementQuery(demands=f"priority {priority}")
        for priority in sorted(groups)
    }
    placed: dict[TunnelOffer, list[Tunnel]] = {}
    try:
        prepared = _prepare_columns(
            _columns(request, names, delay=False, edges=edges),
            UnitsSettings(
                resolution=cols.units.resolution, precision=cols.units.precision
            ),
            {query.demands: demands[priority] for priority, query in queries.items()},
            tuple(queries.values()),
            question="tunnels",
        )
        kept: set[int] = set()
        planned: dict[tuple[int, int], int | Fraction] = defaultdict(int)
        for priority, query in queries.items():
            taken = planned.copy()
            for edge in topology:
                for older, outside, inside in edge.loads:
                    if older < priority:
                        rate = outside + (inside if older in kept else 0)
                        taken[edge.link, edge.from_] += rate
            answer = _place(
                prepared,
                query,
                (Case(links=unknown),),
                Outputs(forwarding=True),
                1,
                taken={
                    DirectedLink(links[link], nodes[node]): required_units(
                        rate, prepared.q, ("topology", "loads")
                    )
                    for (link, node), rate in taken.items()
                },
            )
            forwarding = answer.outputs.forwarding
            assert forwarding is not None
            result = forwarding[0]
            if isinstance(result, Unavailable):
                raise InputError(
                    ("topology",),
                    f"the placement of the controller's tunnels did not finish: {result.reason}",
                    tuple(topology),
                )
            programs = {
                row.demand: program
                for row, program in zip(result.rows, result.programs, strict=True)
            }
            for offer, demand in zip(groups[priority], demands[priority], strict=True):
                placed[offer] = _tunnels(offer, programs[demand.id], cols.link_rows)
            new = {row for offer in groups[priority] for row in placed[offer]}
            if new == {row for row in installed if priorities[row.mesh] == priority}:
                kept.add(priority)
            else:
                loads = tunnel_loads(request, groups[priority], new)
                for edge, rate in loads.items():
                    planned[edge] += rate
    except InputError as error:
        raise _placement_failure_error(request, error) from error
    return tuple(tunnel for offer in offers for tunnel in placed[offer])
