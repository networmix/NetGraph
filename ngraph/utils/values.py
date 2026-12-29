"""Validation of domain input values."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Set
from fractions import Fraction
from numbers import Integral
from typing import Any, NoReturn, TypeAlias, TypeVar, cast

import numpy as np

from ngraph._errors import InputError, InputPath, InputTypeError

Number: TypeAlias = int | Fraction | float
"""An amount, ratio or factor. A float counts at its exact binary value."""

_NumPyFloat: TypeAlias = np.float16 | np.float32 | np.float64 | np.longdouble

LIMIT = 1 << 62
"""Capacities, offers, costs and weights stay below this bound of NetGraph-Core."""

_READ_ONLY = "read-only: records are immutable. Edit the model to change this value"


def _refuse(*args: object, **kwargs: object) -> NoReturn:
    raise TypeError(_READ_ONLY)


class _FrozenDict(dict):
    """A dict whose contents cannot change; it compares and encodes as a dict."""

    __slots__ = ()

    __init__ = __setitem__ = __delitem__ = clear = pop = popitem = setdefault = (
        update
    ) = __ior__ = _refuse

    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self

    def __reduce__(self):
        return frozen_dict, (dict(self),)


def frozen_dict(items: Mapping[Any, Any] = {}) -> dict:
    """Return a read-only dict holding the given references."""
    result = dict.__new__(_FrozenDict)
    dict.update(result, items)
    return result


# One rule per kind of input field, shared by the typed constructors:
# a field accepts its built-in type or the NumPy scalar of the same kind, stored as
# the built-in value; integers also accept exactly integral floats; booleans are
# never numbers. Each refusal names the field and the value.


def _is_flag(value: object) -> bool:
    return isinstance(value, (bool, np.bool_))


def text(value: object, path: InputPath, *, empty: bool = False) -> str:
    """Read plain text, nonempty by default."""
    if not isinstance(value, str):
        raise InputTypeError(path, "expected text", value)
    plain = str.__str__(value)
    if not plain and not empty:
        raise InputError(path, "expected a nonempty name", value)
    return plain


def optional_text(value: object, path: InputPath) -> str | None:
    return None if value is None else text(value, path)


def flag(value: object, path: InputPath) -> bool:
    """Read a Python or NumPy boolean as a plain bool."""
    if not _is_flag(value):
        raise InputTypeError(path, "expected bool", value)
    return bool(value)


_T = TypeVar("_T", bound=str)


def choice(value: object, path: InputPath, values: tuple[_T, ...]) -> _T:
    """Check a closed set of strings without accepting enum objects by identity."""
    plain = text(value, path, empty=True)
    if plain not in values:
        raise InputError(path, f"expected one of {', '.join(values)}", value)
    return cast(_T, plain)


def as_fraction(value: Number | np.floating | np.integer) -> Fraction:
    """Convert a checked number without narrowing a NumPy scalar."""
    if type(value) is Fraction:
        return value
    if isinstance(value, (int, np.integer)):
        return Fraction(int(value))
    return Fraction(*cast(float | Fraction | _NumPyFloat, value).as_integer_ratio())


def physical_amount(
    value: object, path: InputPath, *, positive: bool = False
) -> Number:
    """Read a finite exact amount without narrowing wide NumPy floats."""
    if type(value) is float:
        number = value
        if not math.isfinite(number):
            raise _amount_range(path, value, positive)
    elif type(value) is int:
        number = value
    elif isinstance(value, Fraction):
        number = value
    elif isinstance(value, Integral) and not isinstance(
        value, (bool, np.bool_, np.timedelta64)
    ):
        number = int(value)
    elif isinstance(value, (float, np.floating)):
        if isinstance(value, np.floating) and value.dtype.itemsize > 8:
            if not np.isfinite(value):
                raise _amount_range(path, value, positive)
            number = as_fraction(value)
        else:
            number = float(value)
            if not math.isfinite(number):
                raise _amount_range(path, value, positive)
    else:
        raise InputTypeError(path, "expected a finite real number", value)
    if number < 0 or (positive and number == 0):
        raise _amount_range(path, value, positive)
    return number


def _amount_range(path: InputPath, value: object, positive: bool) -> InputError:
    sign = "positive" if positive else "nonnegative"
    return InputError(path, f"expected a finite {sign} amount", value)


def integer(
    value: object,
    path: InputPath,
    *,
    minimum: int | None = 0,
    maximum: int | None = None,
) -> int:
    """Read an integer or exactly integral float, excluding booleans and fractions."""
    if type(value) is int:
        number = value
    elif isinstance(value, Integral) and not isinstance(
        value, (bool, np.bool_, np.timedelta64)
    ):
        number = int(value)
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, np.floating) and np.isfinite(value):
        number, denominator = cast(_NumPyFloat, value).as_integer_ratio()
        if denominator != 1:
            raise InputTypeError(path, "expected an integer", value)
    else:
        raise InputTypeError(path, "expected an integer", value)
    if (minimum is not None and number < minimum) or (
        maximum is not None and number >= maximum
    ):
        raise InputError(
            path, f"integer outside [{_bound(minimum)}, {_bound(maximum)})", value
        )
    return number


def _bound(n: int | None) -> str:
    if n is None:
        return "inf"
    if n >= 1 << 20 and n & (n - 1) == 0:
        return f"2^{n.bit_length() - 1}"
    return str(n)


def collection(value: object, path: InputPath) -> tuple:
    """Own an ordered iterable, preserving the caller's order."""
    kind = type(value)
    # Python's iteration protocol also accepts the sequence fallback.
    if isinstance(value, np.ndarray) and not value.ndim:
        raise InputTypeError(path, "expected a collection", value)
    if isinstance(value, Set):
        raise InputTypeError(
            path, "expected an ordered collection (received a set-like value)", value
        )
    if isinstance(value, (str, bytes, Mapping)) or (
        getattr(kind, "__iter__", None) is None
        and getattr(kind, "__getitem__", None) is None
    ):
        raise InputTypeError(path, "expected a collection", value)
    return tuple(cast(Iterable, value))


def own(record: object, **values: object) -> None:
    """Store checked field values on a frozen record during its construction."""
    for name, value in values.items():
        if getattr(record, name) is not value:
            object.__setattr__(record, name, value)
