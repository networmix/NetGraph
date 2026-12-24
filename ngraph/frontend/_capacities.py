"""Capacity that each link direction has left in a case."""

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from fractions import Fraction
from typing import cast

import numpy as np
from netlab_model import (
    CaseRows,
    Model,
    Request,
    RequestNetwork,
    case_capacities,
    resolved_network,
)
from numpy.typing import NDArray

from ngraph.analysis.units import _capacity_units, validate_resolution
from ngraph.utils.values import Number


@dataclass(frozen=True, slots=True)
class _Wires:
    """The parts of a request that `case_capacities` reads."""

    model: Model
    network: RequestNetwork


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
    model: Model, case: CaseRows, q: Number
) -> tuple[tuple[Fraction, Fraction], ...]:
    """Read the capacity that a case leaves in each direction, as a placement uses it.

    `max_utilization` divides the load of a direction by this capacity. The
    live circuits of a link keep their share of its capacity, rounded down to
    whole units of the answer's quantum `q`. A direction has zero if the case
    takes away its link, one of its ends or the direction itself, or drops the
    traffic there. Add the elements under a hard drain to `case`.

    The pairs follow `link_rows` of `netlab_model.resolved_network`. Each gives
    the direction from `end_a`, then from `end_b`, in the model's unit of rate.

    **Raises**

    - `ngraph.InputError` for an invalid quantum or a positive capacity below it.
    """
    network = resolved_network(model)
    quantum = Fraction(validate_resolution(q))
    columns = network.capacity.from_a, network.capacity.from_b
    rows = network.link_rows

    def units(value: Number, index: int, side: int) -> int:
        path = ("network", "link_capacity", index, side)
        return _capacity_units(value, quantum, path)

    left = np.array(
        [
            [units(column.value_at(i), i, side) for side, column in enumerate(columns)]
            for i in range(len(rows))
        ],
        dtype=np.int64,
    ).reshape(len(rows), 2)
    source = cast(Request, _Wires(model, network))
    positions = {int(row): i for i, row in enumerate(rows)}
    for row, amount in case_capacities(source, case.circuits).items():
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
