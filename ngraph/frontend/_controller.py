"""Lay the LSPs of controllers for one reading of a network."""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from fractions import Fraction

from ngraph._errors import InputError
from ngraph.analysis.cases import Case
from ngraph.analysis.flow_results import Outputs, Program, Unavailable
from ngraph.analysis.placement import PlacementQuery, _place
from ngraph.analysis.preparation import _prepare_columns
from ngraph.analysis.units import required_units
from ngraph.model._typed_network import DirectedLink
from ngraph.model.demand import Demand
from ngraph.utils.values import Number

Loads = Mapping[DirectedLink, Iterable[tuple[int, Number]]]
"""What each direction carries beside the meshes, as (priority, rate)."""


class _ControllerFailure(InputError):
    """The controller did not produce an installation."""


def _prepare_round(columns, settings, demands):
    groups: dict[int, list[Demand]] = defaultdict(list)
    for demand in demands:
        groups[demand.priority].append(demand)
    queries = {
        priority: PlacementQuery(demands=f"priority {priority}")
        for priority in sorted(groups)
    }
    prepared = _prepare_columns(
        columns,
        settings,
        {query.demands: groups[priority] for priority, query in queries.items()},
        tuple(queries.values()),
        question="tunnels",
    )
    return queries, prepared


def _programs(
    columns, settings, demands: Sequence[Demand], unknown: tuple[int, ...], loads: Loads
) -> tuple[Program, ...]:
    """The LSPs of each demand, laid as a placement question lays them.

    The controllers of a priority plan on what is left by the plans of older meshes
    and by the older `loads`. The links in `unknown` do not count.
    """
    queries, prepared = _prepare_round(columns, settings, demands)
    planned: dict[DirectedLink, int] = defaultdict(int)
    """Units that the older meshes plan on a direction."""
    placed: dict[str, Program] = {}
    for priority, query in queries.items():
        taken = planned.copy()
        for edge, rows in loads.items():
            rate = sum(
                (Fraction(r) for older, r in rows if older < priority), Fraction()
            )
            if rate:
                taken[edge] += required_units(rate, prepared.q, ("topology", "loads"))
        answer = _place(
            prepared,
            query,
            (Case(links=unknown),),
            Outputs(forwarding=True),
            1,
            taken=taken,
        )
        forwarding = answer.outputs.forwarding
        assert forwarding is not None
        result = forwarding[0]
        if isinstance(result, Unavailable):
            raise _ControllerFailure(
                ("topology",),
                f"the placement of the controller's tunnels did not finish: {result.reason}",
                len(demands),
            )
        for row, program in zip(result.rows, result.programs, strict=True):
            assert program is not None
            placed[row.demand] = program
            for lsp in program.tunnels:
                for hop in lsp.hops or ():
                    if isinstance(hop, DirectedLink):
                        planned[hop] += lsp.planned_bandwidth
    return tuple(placed[demand.id] for demand in demands)


def _paths(program: Program) -> Iterable[tuple[int, tuple[int, ...]]]:
    """The number and the links of each LSP that has a path."""
    for number, lsp in enumerate(program.tunnels):
        if lsp.hops:
            yield (
                number,
                tuple(hop.link for hop in lsp.hops if isinstance(hop, DirectedLink)),
            )
