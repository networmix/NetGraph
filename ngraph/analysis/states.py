"""Recognize bounded native forwarding failures."""

from collections.abc import Callable
from typing import ParamSpec, TypeVar

from netgraph_core import ForwardingConvergenceError
from netlab_model import ForwardingFailure


class _LossIteration(Exception):
    """The native forwarding operation did not settle."""

    def __init__(self, message: str):
        super().__init__(message)
        self.failure = ForwardingFailure("loss_iteration", message)


_P = ParamSpec("_P")
_T = TypeVar("_T")


def native_forwarding(
    operation: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs
) -> _T:
    """Normalise Core's outcome at a native forwarding call, not its setup."""
    try:
        return operation(*args, **kwargs)
    except ForwardingConvergenceError as exc:
        raise _LossIteration(str(exc)) from exc
