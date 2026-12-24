"""Capacity that each link direction has left in a case."""

from collections.abc import Collection, Iterable
from fractions import Fraction

import numpy as np
from netlab_model import (
    CaseRows,
    Fullest,
    Model,
    Request,
    ScopeKey,
    address_order,
    case_capacities,
    resolved_network,
)
from numpy.typing import NDArray

from ngraph._errors import InputError
from ngraph.analysis.units import _capacity_units, validate_resolution
from ngraph.utils.values import Number, integer, physical_amount


def load_rank(model: Model, item: Fullest):
    """Order the most loaded direction first; an equal load goes by address."""
    wire, sender = item.edge
    return (
        -Fraction(item.load, item.capacity),
        address_order(model.links.addresses[wire]),
        address_order(model.nodes.addresses[sender]),
    )


def scope_keys(request: Request) -> tuple[ScopeKey, ...]:
    """Name the domain or mesh whose loads each forwarding model carries."""
    keys: list[ScopeKey] = []
    for forwarding in request.forwarding_models:
        assert forwarding.domain is not None
        name = request.model.domains.addresses[forwarding.domain]
        keys.append(
            ("domain", name)
            if forwarding.mesh is None
            else ("mesh", f"{name}/{forwarding.mesh}")
        )
    return tuple(keys)


def withdraw(
    units: NDArray[np.int64],
    ends: tuple[NDArray, NDArray],
    *,
    nodes: Collection[int],
    links: Collection[int],
    directions: Iterable[tuple[int, int]],
) -> None:
    """Set to zero the directions that a case closes, by link position and side."""
    for link, side in directions:
        units[link, side] = 0
    units[list(links)] = 0
    if nodes:
        closed = tuple(nodes)
        units[np.isin(ends[0], closed) | np.isin(ends[1], closed)] = 0


def available_capacities(
    model: Model,
    case: CaseRows,
    q: Number,
    capacities: Iterable[tuple[int, int | Fraction]] = (),
) -> tuple[tuple[Fraction, Fraction], ...]:
    """Read the capacity that a case leaves in each direction, as a placement uses it.

    `max_utilization` divides the load of a direction by this capacity. The
    live circuits of a link keep their share of its capacity, rounded down to
    whole units of the answer's quantum `q`. A direction has zero if the case
    takes away its link, one of its ends or the direction itself, or drops the
    traffic there. Add the elements under a hard drain to `case`.

    In a time run a campaign can give links another capacity than the model
    writes. `case` does not show that. For the state of such a run also pass its
    `EffectiveTimeCase.capacities`, pairs of a link row and its capacity now, or
    those links are read with the capacity of the model.

    The pairs of the result follow `link_rows` of
    `netlab_model.resolved_network`. Each gives the direction from `end_a`, then
    from `end_b`, in the model's unit of rate.

    **Raises**

    - `ngraph.InputError` for an invalid quantum or a positive capacity below it.
    - `ngraph.InputError` for a noninteger row in `capacities`, or one `link_rows` lacks.
    - `ngraph.InputError` for a row in `capacities` that is given twice.
    - `ngraph.InputError` for a new capacity that is negative or not finite.
    """
    network = resolved_network(model)
    quantum = Fraction(validate_resolution(q))
    columns = network.capacity.from_a, network.capacity.from_b
    rows = network.link_rows
    positions = {int(row): i for i, row in enumerate(rows)}
    installed: dict[int, Fraction] = {}
    for i, (given, value) in enumerate(capacities):
        row = integer(given, ("capacities", i, 0))
        if row not in positions:
            raise InputError(
                ("capacities", i, 0), "expected the row of a forwarding link", row
            )
        if row in installed:
            raise InputError(
                ("capacities", i), "expected one capacity for each link", row
            )
        installed[row] = Fraction(physical_amount(value, ("capacities", i, 1)))

    def units(value: Number, index: int, side: int) -> int:
        path = ("network", "link_capacity", index, side)
        return _capacity_units(value, quantum, path)

    left = np.array(
        [
            [
                units(installed.get(row, column.value_at(i)), i, side)
                for side, column in enumerate(columns)
            ]
            for row, i in positions.items()
        ],
        dtype=np.int64,
    ).reshape(len(rows), 2)
    for row, amount in case_capacities(
        model, network, case.circuits, installed.items()
    ).items():
        index = positions[row]
        pair = amount if isinstance(amount, tuple) else (amount, amount)
        left[index] = [units(value, index, side) for side, value in enumerate(pair)]
    withdraw(
        left,
        (network.a, network.b),
        nodes={*case.nodes, *case.drop_nodes},
        links={
            positions[row]
            for row in (*case.links, *case.drop_links)
            if row in positions
        },
        directions=(
            (positions[row], int(sender != network.a[positions[row]]))
            for row, sender in (*case.edges, *case.drop_edges)
            if row in positions
        ),
    )
    return tuple((a * quantum, b * quantum) for a, b in left.tolist())
