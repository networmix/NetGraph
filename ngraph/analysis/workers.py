"""Validate worker counts and schedule independent cases in caller order."""

import os
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Literal, TypeVar

from ngraph.utils.values import integer

Workers = int | Literal["auto"]
"""An upper bound on worker threads: a positive integer, or ``"auto"`` for the CPU count."""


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
    """Return results in case order. The caller owns any supplied executor."""
    if workers == 1 or len(cases) < 2:
        return tuple(solve(case) for case in cases)
    if executor is not None:
        futures = [executor.submit(solve, case) for case in cases]
        return tuple(future.result() for future in futures)
    with ThreadPoolExecutor(max_workers=workers) as local:
        return schedule_cases(cases, solve, workers, executor=local)


def finished_cases(
    cases: Sequence[_Job],
    solve: Callable[[_Job], _Result],
    workers: int,
    executor: ThreadPoolExecutor | None,
) -> Iterator[tuple[int, _Result]]:
    """Yield positions and results as they finish, so no case waits for a slow one.

    The error raised is that of the first failing case, whatever finished first.
    """
    if executor is None:
        yield from enumerate(map(solve, cases))
        return
    running: dict[Future[_Result], int] = {}
    for i in range(len(cases) + 1):
        while len(running) == 2 * workers or i == len(cases) and running:
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            if any(future.exception() is not None for future in done):
                # Every case before a failing one has been submitted.
                wait(running)
                done = sorted(running, key=running.__getitem__)
            for future in done:
                yield running.pop(future), future.result()
        if i < len(cases):
            running[executor.submit(solve, cases[i])] = i
