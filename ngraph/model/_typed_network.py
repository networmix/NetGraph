"""Column-based networks and their indexed identities."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Any, TypeAlias, TypeVar

import numpy as np
from numpy.typing import ArrayLike, NDArray

from ngraph._errors import InputError, InputPath, InputTypeError
from ngraph.utils.values import (
    LIMIT,
    Number,
    as_fraction,
    collection,
    flag,
    integer,
    own,
    physical_amount,
    text,
)


@dataclass(frozen=True, slots=True)
class DirectedLink:
    """One direction of a physical link, given by the node that sends."""

    link: int
    """The index of the physical link in the network columns."""
    from_: int
    """The sending node index. It must be an end of the link when bound."""

    def __post_init__(self) -> None:
        own(
            self,
            link=integer(self.link, ("link",)),
            from_=integer(self.from_, ("from_",)),
        )


def _sending_side(source: int, target: int, ref: DirectedLink) -> int:
    if ref.from_ == source:
        return 0
    if ref.from_ == target:
        return 1
    raise InputError(("from_",), "sending node is not an end of the link", ref.from_)


@dataclass(frozen=True, slots=True)
class RoutingDomain:
    """A network's routing domain and whether it permits transit."""

    nodes: Sequence[int]
    transit: bool = False

    def __post_init__(self) -> None:
        nodes = []
        seen = set()
        for i, raw in enumerate(collection(self.nodes, ("nodes",))):
            path = ("nodes", i)
            node = integer(raw, path)
            if node in seen:
                raise InputError(path, "expected nonempty distinct node indices", raw)
            seen.add(node)
            nodes.append(node)
        if not nodes:
            raise InputError(
                ("nodes",), "expected nonempty distinct node indices", self.nodes
            )
        own(self, nodes=tuple(nodes), transit=flag(self.transit, ("transit",)))


@dataclass(frozen=True, slots=True)
class SyntheticIngress:
    """The connection from the virtual head of a source pool to one of its nodes."""

    owner: int
    source: int
    tail: int | None = None


EdgeRef: TypeAlias = DirectedLink | SyntheticIngress
"""A direction of a physical link, or the attachment of a source pool."""


_Scalar = TypeVar("_Scalar", bound=np.generic)


def _read_only(array: NDArray[_Scalar]) -> NDArray[_Scalar]:
    """Publish a private array through a read-only buffer that retains its storage."""
    array.setflags(write=False)
    return np.asarray(array.data.toreadonly())


def _owned(values, name, length, dtype, check, lower=None, upper=None) -> NDArray[Any]:
    # Inference on a Python sequence could hide mixed scalars (e.g. True and 1).
    path = (name,)
    raw = values
    values = (
        values if isinstance(values, np.ndarray) else np.asarray(values, dtype=object)
    )
    if values.ndim != 1 or (length is not None and len(values) != length):
        expected = (
            "a one-dimensional column" if length is None else f"shape ({length},)"
        )
        raise InputTypeError(
            path, f"expected {expected}, not shape {values.shape}", raw
        )
    kind = values.dtype.kind
    native = (
        (dtype is np.int64 and kind in "iu")
        or (dtype is np.bool_ and kind == "b")
        or (dtype is np.float64 and kind == "f" and values.dtype.itemsize <= 8)
    )
    valid = native and (
        not len(values)
        or (
            (lower is None or values.min().item() >= lower)
            and (upper is None or values.max().item() < upper)
            and (kind != "f" or np.isfinite(values).all())
        )
    )
    if valid:
        column = np.array(values, dtype=dtype, copy=True)
    else:
        checked = (check(value, (name, i)) for i, value in enumerate(values))
        if dtype is np.float64:
            amounts = list(checked)
            storage = (
                np.float64 if all(type(value) is float for value in amounts) else object
            )
            column = np.array(amounts, dtype=storage)
        else:
            column = np.fromiter(checked, dtype=dtype, count=len(values))
    return _read_only(column)


def _directional(values, name, size, dtype, check, lower, upper=None):
    """Own a column as one row per link, in sending-end order."""
    if (
        isinstance(values, np.ndarray)
        and values.ndim == 1
        and values.dtype.kind in "iuf"
    ):
        scalar = _owned(values, name, size, dtype, check, lower, upper)
        return _read_only(np.repeat(scalar[:, None], 2, axis=1)), (False,) * size
    if isinstance(values, np.ndarray):
        if values.ndim not in (1, 2) or (values.ndim == 2 and values.shape[1] != 2):
            raise InputTypeError(
                (name,), "expected a column of scalars or pairs", values
            )
        rows = values
    else:
        rows = collection(values, (name,))
    if len(rows) != size:
        raise InputTypeError((name,), f"expected {size} values, one per link", values)
    paired = []
    checked = []
    for i, value in enumerate(rows):
        pair = isinstance(value, (tuple, list, np.ndarray))
        paired.append(pair)
        if pair:
            if (isinstance(value, np.ndarray) and value.ndim != 1) or len(value) != 2:
                raise InputTypeError(
                    (name, i), "expected two directional values", value
                )
            checked.extend(check(side, (name, i, j)) for j, side in enumerate(value))
        else:
            checked.extend((check(value, (name, i)),) * 2)
    storage = (
        object
        if dtype is np.float64 and any(type(value) is not float for value in checked)
        else dtype
    )
    return _read_only(np.array(checked, dtype=storage).reshape(size, 2).copy()), tuple(
        paired
    )


def _facts(values, name, size):
    if values is None:
        return None
    items = (
        tuple(values)
        if isinstance(values, np.ndarray) and values.ndim == 1
        else collection(values, (name,))
    )
    if len(items) != size:
        raise InputTypeError((name,), f"expected {size} node facts", values)
    return tuple(
        None if value is None else flag(value, (name, i))
        for i, value in enumerate(items)
    )


@dataclass(frozen=True, slots=True, eq=False, init=False)
class Network:
    """Physical links in column order, with two directions per link.

    A scalar capacity or metric applies to both senders. A pair gives the
    value from the declared source, then the value from the target.
    The optional delay column follows that order and does not affect routing.
    Numerical columns are read-only, with exact integer and rational amounts.
    Parallel links remain distinct; a physical link must join two different nodes.

    Example:
        >>> physical = Network(("SAT", "GW"), (0,), (1,), ((100, 0),), (1,))
        >>> physical.link_capacity.tolist()
        [[100, 0]]
    """

    node_names: NDArray[np.object_]
    link_source: NDArray[np.int64]
    link_target: NDArray[np.int64]
    link_capacity: NDArray
    link_metric: NDArray[np.int64]
    node_local_repair: tuple[bool | None, ...] | None
    node_switchover: tuple[bool | None, ...] | None
    routing_domains: tuple[RoutingDomain, ...]
    link_delay: NDArray[np.object_] | None
    _capacity_pairs: tuple[bool, ...] = field(init=False, repr=False)

    def __init__(
        self,
        node_names: Sequence[str] | NDArray[np.str_] | NDArray[np.object_],
        link_source: ArrayLike,
        link_target: ArrayLike,
        link_capacity: Sequence[Number | tuple[Number, Number]] | NDArray,
        link_metric: Sequence[int | tuple[int, int]] | NDArray,
        node_local_repair: Sequence[bool | None] | NDArray | None = None,
        node_switchover: Sequence[bool | None] | NDArray | None = None,
        routing_domains: Sequence[RoutingDomain] = (),
        *,
        link_delay: Sequence[Number | tuple[Number, Number]] | NDArray | None = None,
    ) -> None:
        names = _owned(node_names, "node_names", None, object, text)
        nodes = len(names)
        if len(set(names)) != nodes:
            raise InputError(("node_names",), "expected unique names", node_names)
        endpoint = partial(integer, maximum=nodes)
        source = _owned(link_source, "link_source", None, np.int64, endpoint, 0, nodes)
        links = len(source)
        target = _owned(link_target, "link_target", links, np.int64, endpoint, 0, nodes)
        equal = np.flatnonzero(source == target)
        if len(equal):
            i = int(equal[0])
            raise InputError(
                ("link_target", i), "link ends must be different nodes", int(target[i])
            )
        capacity, pairs = _directional(
            link_capacity, "link_capacity", links, np.float64, physical_amount, 0
        )
        metric, _ = _directional(
            link_metric,
            "link_metric",
            links,
            np.int64,
            partial(integer, minimum=1, maximum=LIMIT),
            1,
            LIMIT,
        )
        delay = None
        if link_delay is not None:
            delay, _ = _directional(link_delay, "link_delay", links, object, _delay, 0)
        repair = _facts(node_local_repair, "node_local_repair", nodes)
        switchover = _facts(node_switchover, "node_switchover", nodes)
        domains = collection(routing_domains, ("routing_domains",))
        for i, domain in enumerate(domains):
            path = ("routing_domains", i)
            if not isinstance(domain, RoutingDomain):
                raise InputTypeError(path, "expected RoutingDomain", domain)
            for j, node in enumerate(domain.nodes):
                integer(node, (*path, "nodes", j), maximum=nodes)
        for name, value in (
            ("node_names", names),
            ("link_source", source),
            ("link_target", target),
            ("link_capacity", capacity),
            ("link_metric", metric),
            ("_capacity_pairs", pairs),
            ("node_local_repair", repair),
            ("node_switchover", switchover),
            ("routing_domains", domains),
            ("link_delay", delay),
        ):
            object.__setattr__(self, name, value)

    def _capacity_path(self, link: int, side: int) -> InputPath:
        path: InputPath = ("network", "link_capacity", link)
        return (*path, side) if self._capacity_pairs[link] else path


def _delay(value, path):
    return as_fraction(physical_amount(value, path))
