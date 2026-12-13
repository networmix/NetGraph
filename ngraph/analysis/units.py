"""Exact physical conversion, unit reports and the choice of one resolution."""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable, Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Literal, TypeAlias

import numpy as np
from numpy.typing import NDArray

from ngraph._errors import (
    InputError,
    InputPath,
    UnitRangeError,
    _SubQuantumCapacityError,
)
from ngraph.model.demand import DistributedTE, Mesh
from ngraph.results import (
    InputConstraint,
    RangeConstraint,
    SplitCountConstraint,
    UnitsReport,
)
from ngraph.utils.values import Number, as_fraction, integer, physical_amount

LIMIT = 1 << 62
_FLOAT_INT_LIMIT = 1 << 53
_RANGE_MESSAGE = "the amount is at or above the bound of the units domain (2^62 units)"
_InputKind: TypeAlias = Literal[
    "capacity", "demand", "offer", "design", "min_unreserved"
]
RESOLUTIONS = tuple(2.0**exponent for exponent in range(32, -33, -1))


@dataclass(frozen=True)
class UnitsSettings:
    """The bandwidth unit q ("auto" or a power of two) and relative precision."""

    resolution: Literal["auto"] | Number = "auto"
    precision: Number = 0.001

    def __post_init__(self) -> None:
        resolution = (
            "auto"
            if isinstance(self.resolution, str) and self.resolution == "auto"
            else validate_resolution(self.resolution)
        )
        precision = physical_amount(self.precision, ("precision",), positive=True)
        if precision > 0.5:
            raise InputError(
                ("precision",), "expected a number at most 0.5", self.precision
            )
        object.__setattr__(self, "resolution", resolution)
        object.__setattr__(self, "precision", precision)


def validate_resolution(q: Number, path: InputPath = ("resolution",)) -> float:
    value = physical_amount(q, path, positive=True)
    if value not in RESOLUTIONS:
        raise InputError(path, "expected a power of two from 2^-32 through 2^32", q)
    return float(value)


def _fits_float(value: Number) -> bool:
    return isinstance(value, float) or (
        isinstance(value, int) and value <= _FLOAT_INT_LIMIT
    )


def _range_error(
    path: InputPath, value: Number, q: Number, units: int
) -> UnitRangeError:
    return UnitRangeError(path, _RANGE_MESSAGE, value, Fraction(q), units)


def _check_capacity_quantum(value: Number, q: Number, path: InputPath) -> None:
    if 0 < value < q:
        raise _SubQuantumCapacityError(path, value, Fraction(q))


def _capacity_units(value: Number, q: Number, path: InputPath) -> int:
    _check_capacity_quantum(value, q, path)
    numerator, denominator = value.as_integer_ratio()
    q_num, q_den = q.as_integer_ratio()
    units = (numerator * q_den) // (denominator * q_num)
    if units >= LIMIT:
        raise _range_error(path, value, q, units)
    return units


def capacity_units(value: Number, q: Number, path: InputPath) -> int:
    """Round available capacity down to whole units."""
    return _capacity_units(physical_amount(value, path), validate_resolution(q), path)


def _capacity_outside_domain(values, q: float):
    return (values >= q * LIMIT) | ((values > 0) & (values < q))


def _capacity_array(values: NDArray[np.float64], q: float) -> NDArray[np.int64]:
    # Inputs have already passed the range check. Division by a power of
    # two is exact at quotients of one or more, and truncation floors them.
    return (values / q).astype(np.int64)


def required_units(
    volume: Number, q: Number, path: InputPath, *, scale: Number = 1
) -> int:
    """Scale an exact amount that must fit, then round it up once."""
    amount = physical_amount(volume, path)
    factor = physical_amount(scale, ("scale",), positive=True)
    quantum = validate_resolution(q)
    numerator, denominator = amount.as_integer_ratio()
    if factor != 1:
        scale_num, scale_den = factor.as_integer_ratio()
        numerator *= scale_num
        denominator *= scale_den
    q_num, q_den = quantum.as_integer_ratio()
    units = -(-(numerator * q_den) // (denominator * q_num))
    if units >= LIMIT:
        value = amount if factor == 1 else Fraction(numerator, denominator)
        raise _range_error(path, value, quantum, units)
    return units


def _input_units(kind: _InputKind, amount: Number, q: float, path: InputPath) -> int:
    if kind == "capacity":
        return _capacity_units(amount, q, path)
    return required_units(amount, q, path)


def _range_units(
    atoms: tuple[tuple[Hashable, _InputKind, Number, InputPath], ...],
    binary_rows: list[int],
    binary_values: np.ndarray,
    exact_rows: list[int],
    q: float,
) -> dict[Hashable, int]:
    if np.any(_capacity_outside_domain(binary_values, q)):
        # Use the declared order when a float and an exact amount both fail.
        return {
            label: _input_units(kind, amount, q, path)
            for label, kind, amount, path in atoms
        }
    units = [0] * len(atoms)
    values = _capacity_array(binary_values, q).tolist()
    for row, value in zip(binary_rows, values, strict=True):
        units[row] = value
    for row in exact_rows:
        _, kind, amount, path = atoms[row]
        units[row] = _input_units(kind, amount, q, path)
    return {atom[0]: value for atom, value in zip(atoms, units, strict=True)}


def split_units(total: int, members: int) -> tuple[int, ...]:
    """Allocate a declared total in canonical quotient/remainder order."""
    integer(total, ("total",))
    integer(members, ("members",), minimum=1)
    quotient, remainder = divmod(total, members)
    return tuple(quotient + (i < remainder) for i in range(members))


def forwarding_amounts(declaration, path: InputPath):
    """Bandwidth operands of a forwarding declaration, in input order."""
    if isinstance(declaration, Mesh) and isinstance(declaration.routing, DistributedTE):
        yield (
            "min_unreserved",
            declaration.routing.min_unreserved_bandwidth,
            (*path, "routing", "min_unreserved_bandwidth"),
        )


def demand_amounts(demands, path: InputPath):
    for i, demand in enumerate(demands):
        at = (*path, i)
        yield "demand", demand.rate, (*at, "rate")
        yield from forwarding_amounts(demand.forwarding, (*at, "forwarding"))


def question_inputs(query, path: InputPath):
    """A capacity question's ordered physical operands, before binding."""
    if query.offer is not None:
        yield "offer", query.offer, (*path, "offer")
    if query.design_demand is not None:
        yield "design", query.design_demand, (*path, "design_demand")
    yield from forwarding_amounts(query.forwarding, (*path, "forwarding"))


def check_amounts(q: Number, inputs) -> None:
    """Check all declared amounts at this quantum before binding their owner."""
    amount_units_at(q, dict(enumerate(inputs)))


_Amount = tuple[_InputKind, Number, InputPath]


def amount_units_at(
    q: Number, inputs: Mapping[Hashable, _Amount]
) -> dict[Hashable, int]:
    """The same ordered range check for planned and already-prepared inputs."""
    quantum = validate_resolution(q)
    atoms: tuple[tuple[Hashable, _InputKind, Number, InputPath], ...] = tuple(
        (key, kind, physical_amount(amount, path), path)
        for key, (kind, amount, path) in inputs.items()
    )
    if len(atoms) <= 8:
        return {
            key: _input_units(kind, amount, quantum, path)
            for key, kind, amount, path in atoms
        }
    binary_rows, binary, exact_rows = [], [], []
    for row, (_, kind, amount, _) in enumerate(atoms):
        if kind == "capacity" and _fits_float(amount):
            binary_rows.append(row)
            binary.append(amount)
        else:
            exact_rows.append(row)
    return _range_units(
        atoms, binary_rows, np.asarray(binary, dtype=np.float64), exact_rows, quantum
    )


def split_count(
    nodes: int, directed_links: int, groups: Iterable[tuple[InputPath, int, int]]
):
    """Choose the largest static group count; the floor and then first group win ties."""
    floor = Fraction(nodes + directed_links, 4) + 2
    chosen = (None, 0, 0, floor)
    for name, demands, tunnels in groups:
        count = max(demands, 1) * floor + tunnels
        if count > chosen[3]:
            chosen = (name, demands, tunnels, count)
    return chosen


def _minimum_capacity(inputs):
    # min keeps the first equal value, preserving preparation's insertion order.
    minimum = min(
        (
            (path, value)
            for kind, value, path in inputs.values()
            if value > 0 and kind == "capacity"
        ),
        key=lambda atom: atom[1],
        default=None,
    )
    return None if minimum is None else (minimum[0], as_fraction(minimum[1]))


def _bounds(inputs, precision, count):
    # Floor and ceiling can each move an input by almost one quantum.
    tightest = min(
        ((path, as_fraction(value)) for _, value, path in inputs.values() if value > 0),
        key=lambda item: item[1],
        default=None,
    )
    capacity = _minimum_capacity(inputs)
    precision = as_fraction(precision)
    input_bound = precision * tightest[1] if tightest else None
    split_bound = precision * capacity[1] / count if capacity else None
    return tightest, capacity, input_bound, split_bound


def make_report(
    q,
    settings,
    scope,
    bounds,
    nodes,
    directed_links,
    group_count,
    limited_by,
    range_limit,
    capacity_sum,
    cost_sum,
):
    """Describe the selected unit's input/count budget and range; never observe traffic."""
    group, demands, tunnels, count = group_count
    tightest, capacity, input_upper, upper = bounds
    q = Fraction(q)
    precision = as_fraction(settings.precision)
    split_bound = None
    if capacity is not None:
        assert upper is not None
        split_bound = SplitCountConstraint(
            capacity[0],
            capacity[1],
            nodes,
            directed_links,
            group,
            demands,
            tunnels,
            count,
            upper,
            q <= upper,
        )
    terms = []
    if tightest:
        terms.append(q / tightest[1])
    if capacity:
        terms.append(q * count / capacity[1])
    achieved = max(terms) if terms else None
    return UnitsReport(
        q=q,
        mode="auto" if settings.resolution == "auto" else "manual",
        precision=precision,
        target_met=achieved is None or achieved <= precision,
        scope=scope,
        limited_by=limited_by,
        achieved_precision=achieved,
        input_bound=InputConstraint(
            tightest[0], tightest[1], input_upper, q <= input_upper
        )
        if tightest is not None and input_upper is not None
        else None,
        split_bound=split_bound,
        range_limit=range_limit,
        augmented_capacity_sum_units=capacity_sum,
        augmented_cost_sum=cost_sum,
    )


def choose_resolution(
    settings: UnitsSettings,
    inputs: Mapping[Hashable, _Amount],
    coefficients: Mapping[Hashable, int],
    count: Fraction,
    graph_range: Callable[[float, int], tuple[int, int]],
    *,
    fixed_amounts: Mapping[Hashable, int] | None = None,
):
    """Select the largest power below both static bounds, then coarsen only for range.

    The callback checks each graph independently, after exact quantization.
    """
    failures: dict[float, tuple[RangeConstraint, UnitRangeError]] = {}
    bounds = _bounds(inputs, settings.precision, count)

    def range_at(q):
        try:
            units = (
                fixed_amounts
                if fixed_amounts is not None
                else amount_units_at(q, inputs)
            )
        except _SubQuantumCapacityError as exc:
            exc.range_limited = limited_by == "range"
            raise
        except UnitRangeError as exc:
            failures[q] = (
                RangeConstraint(
                    "amount", exc.path, Fraction(q), exc.units, LIMIT, False
                ),
                exc,
            )
            return None
        physical = sum(units[label] * n for label, n in coefficients.items())
        try:
            return graph_range(q, physical)
        except UnitRangeError as exc:
            kind = (
                "capacity_sum"
                if exc.reason.startswith("augmented capacity sum")
                else "amount"
            )
            failures[q] = (
                RangeConstraint(kind, exc.path, Fraction(q), exc.units, LIMIT, False),
                exc,
            )
            return None

    if settings.resolution != "auto":
        q = validate_resolution(settings.resolution)
        limited_by = "declared"
    else:
        _, _, input_bound, split_bound = bounds
        upper_bounds = [
            bound for bound in (input_bound, split_bound) if bound is not None
        ]
        if not upper_bounds:
            q, limited_by = RESOLUTIONS[0], "unbounded"
        else:
            bound = min(upper_bounds)
            q = next((q for q in RESOLUTIONS if Fraction(q) <= bound), RESOLUTIONS[-1])
            if Fraction(q) > bound:
                limited_by = "resolution_floor"
            else:
                limited_by = (
                    "input"
                    if input_bound is not None and input_bound == bound
                    else "split_count"
                )
    while (sums := range_at(q)) is None:
        if settings.resolution != "auto" or q == RESOLUTIONS[0]:
            raise failures[q][1]
        q *= 2
        limited_by = "range"
    return (
        q,
        limited_by,
        failures[q / 2][0] if limited_by == "range" else None,
        bounds,
        sums,
    )
