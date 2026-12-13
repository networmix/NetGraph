"""Profiling for NetGraph execution.

Times each named operation: wall clock, and process CPU time across all threads
(native work included). ``cProfile`` records the Python calls of the profiled
thread, and ``tracemalloc`` can record peak memory.
"""

from __future__ import annotations

import cProfile
import pstats
import time
import tracemalloc
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Generator, List, Optional, Tuple

from ngraph.logging import get_logger
from ngraph.utils.values import flag

logger = get_logger(__name__)


def _top_functions(stats: pstats.Stats, limit: int) -> List[Tuple[str, float, int]]:
    """Return (function, total_time, call_count) for the `limit` costliest functions.

    Reads the `stats` mapping of pstats (values are (cc, nc, tt, ct, callers)),
    which typeshed does not declare, hence the getattr.
    """
    stats_data = getattr(stats, "stats", {})
    ranked = sorted(stats_data.items(), key=lambda item: item[1][2], reverse=True)
    return [
        (f"{func[0]}:{func[1]}({func[2]})", stat[2], stat[0])
        for func, stat in ranked[:limit]
    ]


@dataclass
class _StepProfile:
    """Performance profile data for a single named operation.

    Attributes:
        step_name: Operation name.
        step_type: Operation type.
        wall_time: Total wall-clock time in seconds.
        cpu_time: Process CPU time in seconds over the step, all threads and
            native work included; it can exceed ``wall_time``.
        function_calls: Number of function calls during execution.
        memory_peak: Peak traced memory in bytes; None unless memory
            tracking ran for this step.
        cprofile_stats: cProfile statistics for this step.
    """

    step_name: str
    step_type: str
    wall_time: float
    cpu_time: float
    function_calls: int
    memory_peak: Optional[float] = None
    cprofile_stats: Optional[pstats.Stats] = None


class _StepProfiler:
    """CPU profiler for NetGraph execution.

    Profiles each named operation with cProfile.
    """

    def __init__(self, track_memory: bool = False):
        """Initialize the performance profiler.

        Args:
            track_memory: If True, record peak memory per step using tracemalloc.
        """
        self.steps: list[_StepProfile] = []
        self._track_memory: bool = flag(track_memory, ("track_memory",))

    @contextmanager
    def profile_step(
        self, step_name: str, step_type: str
    ) -> Generator[None, None, None]:
        """Profile the enclosed block as one named operation.

        A step profile is appended when the block exits, including on error.

        Args:
            step_name: Name of the operation being profiled.
            step_type: Operation type.

        Yields:
            None
        """
        logger.debug(f"Starting profiling for step: {step_name} ({step_type})")

        start_time = time.perf_counter()
        start_cpu = time.process_time()
        profiler = cProfile.Profile()
        profiler.enable()

        # Per-step tracemalloc, when requested, to capture peak memory. Skipped
        # while another session is tracing, since stopping ours would end it.
        track_memory = self._track_memory and not tracemalloc.is_tracing()
        if track_memory:
            tracemalloc.start()
        elif self._track_memory:
            logger.warning(
                "tracemalloc is already tracing; peak memory for step %s is not "
                "recorded",
                step_name,
            )

        try:
            yield
        finally:
            # The CPU reading sits inside the wall-clock window.
            cpu_time = time.process_time() - start_cpu
            wall_time = time.perf_counter() - start_time

            profiler.disable()

            stats = pstats.Stats(profiler)

            # pstats keeps per-function tuples (cc, nc, tt, ct, callers) in an
            # undeclared `stats` attribute: primitive calls, total calls,
            # internal time, cumulative time. Calls sum cc.
            stats_data = getattr(stats, "stats", {})
            function_calls = sum(stat_tuple[0] for stat_tuple in stats_data.values())

            memory_peak: Optional[float] = None
            if track_memory:
                memory_peak = float(tracemalloc.get_traced_memory()[1])
                tracemalloc.stop()

            step_profile = _StepProfile(
                step_name=step_name,
                step_type=step_type,
                wall_time=wall_time,
                cpu_time=cpu_time,
                function_calls=function_calls,
                memory_peak=memory_peak,
                cprofile_stats=stats,
            )

            self.steps.append(step_profile)

            logger.debug(
                f"Completed profiling for step: {step_name} "
                f"({wall_time:.3f}s wall, {cpu_time:.3f}s CPU, {function_calls:,} calls)"
            )
