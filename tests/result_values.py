"""Value snapshots for immutability and retry tests on native results."""

from collections.abc import Mapping
from dataclasses import fields, is_dataclass

import numpy as np

from ngraph.analysis.outputs import _PhysicalPlan, _PhysicalResult


def snapshot(value):
    """Copy the observed fields, keeping data values independent of object identity."""
    if isinstance(value, np.ndarray):
        if value.dtype.hasobject:
            return (
                value.dtype.str,
                value.shape,
                tuple(snapshot(cell) for cell in value.flat),
            )
        return value.dtype.str, value.shape, value.tobytes()
    if isinstance(value, Mapping):
        return tuple((key, snapshot(member)) for key, member in value.items())
    if isinstance(value, (tuple, list)):
        return tuple(snapshot(item) for item in value)
    if is_dataclass(value):
        return type(value), tuple(
            (field.name, snapshot(getattr(value, field.name)))
            for field in fields(value)
            if field.name not in {"prepared", "query"}
        )
    kind = type(value)
    if isinstance(
        value, (_PhysicalPlan, _PhysicalResult)
    ) or kind.__module__.startswith(("_netgraph_core", "netgraph_core")):
        if hasattr(kind, "__members__"):
            return kind, value.name
        members = [
            (name, getattr(value, name))
            for name in dir(value)
            if not name.startswith("_")
        ]
        return kind, tuple(
            (name, snapshot(member)) for name, member in members if not callable(member)
        )
    return value


def fail_after(patch, owner, name, occurrence):
    """Inject failure just after a named allocation has succeeded."""
    if "." in name:
        parent, name = name.rsplit(".", 1)
        owner = getattr(owner, parent)
    original = getattr(owner, name)
    calls = []

    def fail(*args, **kwargs):
        value = original(*args, **kwargs)
        calls.append(value)
        if len(calls) == occurrence:
            raise MemoryError(f"injected {name}")
        return value

    patch.setattr(owner, name, fail)
    return calls
