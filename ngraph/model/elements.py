"""Physical elements that can be named together in a routing restriction."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TypeVar

from ngraph.model._typed_network import DirectedLink


def _is_sequence(value: object) -> bool:
    return isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    )


_T = TypeVar("_T")


def own_sequence(value: Sequence[_T]) -> Sequence[_T]:
    """Snapshot sequences and keep malformed inputs for a location-aware refusal."""
    return tuple(value) if _is_sequence(value) else value


@dataclass(frozen=True)
class Elements:
    """A set of nodes, links in both directions (`links`) and single directions (`edges`)."""

    nodes: Sequence[int] = ()
    links: Sequence[int] = ()
    edges: Sequence[DirectedLink] = ()

    def __post_init__(self) -> None:
        for name in ("nodes", "links", "edges"):
            object.__setattr__(self, name, own_sequence(getattr(self, name)))
