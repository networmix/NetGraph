"""Validation of domain input values and their immutable JSON form."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Set
from fractions import Fraction
from numbers import Integral
from typing import Any, NoReturn, TypeAlias, TypeVar, cast

import numpy as np

from ngraph._errors import InputError, InputPath, InputTypeError

Number: TypeAlias = int | Fraction | float
"""An amount, ratio or factor. A float denotes the exact binary64 value it holds."""

JSONValue: TypeAlias = (
    None | bool | int | float | str | list["JSONValue"] | dict[str, "JSONValue"]
)
"""JSON data: null, a boolean, a number, a string, or lists and string-keyed mappings
of these.
"""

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


class _FrozenList(list):
    """A list whose contents cannot change; it compares and encodes as a list."""

    __slots__ = ()

    __init__ = __setitem__ = __delitem__ = append = clear = extend = insert = pop = (
        remove
    ) = reverse = sort = __iadd__ = __imul__ = _refuse

    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self

    def __reduce__(self):
        return _frozen_list, (list(self),)


def frozen_dict(items: Mapping[Any, Any] = {}) -> dict:
    """Return a read-only dict holding the given references."""
    result = dict.__new__(_FrozenDict)
    dict.update(result, items)
    return result


def _frozen_list(items: list) -> list:
    result = list.__new__(_FrozenList)
    list.extend(result, items)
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


def optional_text(value: object, path: InputPath, *, empty: bool = False) -> str | None:
    return None if value is None else text(value, path, empty=empty)


def flag(value: object, path: InputPath) -> bool:
    """Read a Python or NumPy boolean as a plain bool."""
    if not _is_flag(value):
        raise InputTypeError(path, "expected bool", value)
    return bool(value)


def optional_flag(value: object, path: InputPath) -> bool | None:
    return None if value is None else flag(value, path)


_T = TypeVar("_T", bound=str)


def choice(value: object, path: InputPath, values: tuple[_T, ...]) -> _T:
    """Check a closed set of strings without accepting enum objects by identity."""
    plain = text(value, path, empty=True)
    if plain not in values:
        raise InputError(path, f"expected one of {', '.join(values)}", value)
    return cast(_T, plain)


def is_number(value: object) -> bool:
    """Whether a value has a type accepted by the exact amount reader."""
    return not isinstance(value, (bool, np.bool_, np.timedelta64)) and isinstance(
        value, (Integral, Fraction, float, np.floating)
    )


def as_fraction(value: Number | np.floating | np.integer) -> Fraction:
    """Convert a checked number without narrowing a NumPy scalar."""
    if type(value) is Fraction:
        return value
    if isinstance(value, (int, np.integer)):
        return Fraction(int(value))
    return Fraction(*value.as_integer_ratio())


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
        number, denominator = value.as_integer_ratio()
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


def optional_integer(
    value: object,
    path: InputPath,
    *,
    minimum: int | None = 0,
    maximum: int | None = None,
) -> int | None:
    if value is None:
        return None
    return integer(value, path, minimum=minimum, maximum=maximum)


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


def _type_name(value: object) -> str:
    kind = type(value)
    return (
        kind.__name__
        if kind.__module__ == "builtins"
        else f"{kind.__module__}.{kind.__name__}"
    )


def _plain(value):
    """Normalize accepted JSON scalars to their plain built-in values."""
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        return float(value)
    if isinstance(value, str):
        return str.__str__(value)
    return value


def frozen_json(
    value: object, path: InputPath = ("attrs",), *, strict_objects: bool = False
) -> JSONValue:
    """Validate finite JSON data and return an immutable copy."""
    if value is None:
        return None
    if type(value) in (bool, str, int, float):
        if not isinstance(value, float) or math.isfinite(value):
            return cast(JSONValue, value)
    if isinstance(value, np.timedelta64):
        amount = value.item()
        if isinstance(amount, int):
            return amount
        raise InputTypeError(
            path, "expected finite JSON data (numpy.timedelta64)", value
        )
    if isinstance(value, (bool, str, int, float, np.bool_, np.integer, np.floating)):
        plain = _plain(value)
        if not isinstance(plain, float) or math.isfinite(plain):
            return plain
    elif isinstance(value, list):
        items = [
            frozen_json(item, (*path, i), strict_objects=strict_objects)
            for i, item in enumerate(value)
        ]
        if type(value) is _FrozenList and all(
            new is old for new, old in zip(items, value, strict=True)
        ):
            return value
        return _frozen_list(items)
    elif isinstance(value, Mapping):
        if strict_objects and not isinstance(value, dict):
            raise InputTypeError(path, "JSON objects must be dict values", value)
        result, same = {}, type(value) is _FrozenDict
        for key, item in value.items():
            if not isinstance(key, str):
                raise InputTypeError(path, "JSON object keys must be strings", key)
            plain = str.__str__(key)
            result[plain] = frozen_json(
                item, (*path, plain), strict_objects=strict_objects
            )
            same = same and plain is key and result[plain] is item
        return cast(dict, value) if same else frozen_dict(result)
    error = InputError if isinstance(value, (float, np.floating)) else InputTypeError
    raise error(path, f"expected finite JSON data ({_type_name(value)})", value)


def frozen_attrs(value: object, path: InputPath = ("attrs",)) -> dict[str, JSONValue]:
    """Validate an attribute mapping and return its read-only JSON form."""
    if not isinstance(value, Mapping):
        raise InputTypeError(path, "expected a mapping", value)
    result = frozen_json(value, path)
    assert isinstance(result, dict)
    return result


def json_copy(
    value: object, path: InputPath = ("attrs",), *, strict_objects: bool = False
) -> JSONValue:
    """Validate finite JSON data and return an editable plain copy."""
    if isinstance(value, list):
        return [
            json_copy(item, (*path, i), strict_objects=strict_objects)
            for i, item in enumerate(value)
        ]
    if isinstance(value, Mapping):
        if strict_objects and not isinstance(value, dict):
            raise InputTypeError(path, "JSON objects must be dict values", value)
        result = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise InputTypeError(path, "JSON object keys must be strings", key)
            plain = str.__str__(key)
            result[plain] = json_copy(
                item, (*path, plain), strict_objects=strict_objects
            )
        return result
    return frozen_json(value, path, strict_objects=strict_objects)


def address_order(value):
    """Compare address steps, using numeric order for counted children."""

    def part(index):
        return (0, int(index)) if index.isascii() and index.isdecimal() else (1, index)

    result = []
    for step in value.split("/"):
        name, _, indices = step.partition("[")
        result.append(
            (name, tuple(map(part, indices[:-1].split("]["))) if indices else ())
        )
    return tuple(result)
