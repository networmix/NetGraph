"""Recognize bounded native forwarding failures."""

from collections.abc import Callable
from typing import TYPE_CHECKING, Literal, ParamSpec, TypeVar

from netgraph_core import ForwardingConvergenceError
from netlab_model import ForwardingFailure

from ngraph.model._typed_network import DirectedLink

if TYPE_CHECKING:
    from ngraph.analysis.topology import _Topology


class _LossIteration(Exception):
    """The native forwarding operation did not settle on some edges."""

    def __init__(
        self,
        message: str,
        edges: tuple[int, ...],
        reason: Literal["period-2", "round-limit"],
    ):
        super().__init__(message)
        self.edges = edges
        self.reason = reason
        self.failure = ForwardingFailure("loss_iteration", message)

    def at(self, topology: "_Topology", priority: int) -> ForwardingFailure:
        """The failure in the words of the network."""
        refs = (topology.edge_refs[edge] for edge in self.edges)
        directions = {
            (ref.link, ref.from_) for ref in refs if isinstance(ref, DirectedLink)
        }
        links = ", ".join(
            f"{topology._link_label(link)} from {topology._public_names[sender]}"
            for link, sender in sorted(directions)
        )
        rounds = (
            "the rounds of the loss rule alternate between states"
            if self.reason == "period-2"
            else f"{64 * len(self.edges)} rounds of the loss rule were not enough"
        )
        return ForwardingFailure(
            "loss_iteration",
            f"capacity sharing did not settle at priority {priority} on links {links}. What "
            f"each of them loses depends on the others, and {rounds}. Try another `resolution`",
        )


_P = ParamSpec("_P")
_T = TypeVar("_T")


def native_forwarding(
    operation: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs
) -> _T:
    """Normalise Core's outcome at a native forwarding call, not its setup."""
    try:
        return operation(*args, **kwargs)
    except ForwardingConvergenceError as exc:
        raise _LossIteration(str(exc), exc.edges, exc.reason) from exc
