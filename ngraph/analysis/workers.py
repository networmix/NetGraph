"""Validate worker counts and schedule independent cases in caller order."""

import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Literal, TypeVar

from ngraph.utils.values import integer

Workers = int | Literal["auto"]
"""A number of worker threads: a positive integer, or ``"auto"`` for the CPU count."""


def checked_workers(workers: object) -> Workers:
    """A worker count: "auto" or a positive integer."""
    if isinstance(workers, str) and workers == "auto":
        return "auto"
    return integer(workers, ("workers",), minimum=1)


def resolve_workers(workers: Workers) -> int:
    if workers == "auto":
        return os.cpu_count() or 1
    return workers


_Result = TypeVar("_Result")
_Job = TypeVar("_Job")


def schedule_cases(
    cases: tuple[_Job, ...],
    solve: Callable[[_Job], _Result],
    workers: int,
    *,
    executor: ThreadPoolExecutor | None = None,
) -> tuple[_Result, ...]:
    """Publish in case order; all worker cleanup completes before an error leaves."""
    if workers == 1 or len(cases) < 2:
        return tuple(solve(case) for case in cases)
    if executor is not None:
        futures = [executor.submit(solve, case) for case in cases]
        return tuple(future.result() for future in futures)
    with ThreadPoolExecutor(max_workers=workers) as local:
        return schedule_cases(cases, solve, workers, executor=local)
