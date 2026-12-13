"""Tests for performance profiling instrumentation."""

import time
import tracemalloc
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import ngraph.profiling._profiler as profiler_module
from ngraph.profiling._profiler import _StepProfiler, _top_functions


class TestStepProfiler:
    def test_step_profiling_basic(self):
        """profile_step records step name, type, wall time and call counts."""
        profiler = _StepProfiler()

        with profiler.profile_step("test_step", "TestStep"):
            time.sleep(0.3)  # waiting, not computing

        assert len(profiler.steps) == 1
        profile = profiler.steps[0]
        assert profile.step_name == "test_step"
        assert profile.step_type == "TestStep"
        assert profile.wall_time >= 0.3
        # Process CPU time, not the wall time spent in the sleep.
        assert profile.cpu_time < 0.1
        assert profile.function_calls >= 1

    def test_step_profiling_with_memory(self):
        """Test step profiling with memory tracking enabled."""
        profiler = _StepProfiler(track_memory=True)

        with profiler.profile_step("mem_step", "MemStep"):
            block = bytearray(2_000_000)
            del block

        (profile,) = profiler.steps
        assert profile.step_name == "mem_step"
        assert profile.memory_peak is not None and profile.memory_peak >= 2_000_000

    def test_memory_peak_is_none_without_tracking_or_when_already_tracing(self, caplog):
        """No tracking: None; another tracemalloc session: None and a warning."""
        profiler = _StepProfiler()
        with profiler.profile_step("plain", "Step"):
            _ = bytearray(1_000_000)
        assert profiler.steps[0].memory_peak is None
        tracking = _StepProfiler(track_memory=True)
        tracemalloc.start()
        try:
            with caplog.at_level("WARNING", logger="ngraph"):
                with tracking.profile_step("traced", "Step"):
                    _ = bytearray(1_000_000)
            assert tracemalloc.is_tracing()
        finally:
            tracemalloc.stop()
        assert tracking.steps[0].memory_peak is None
        assert any("already tracing" in r.getMessage() for r in caplog.records)

    @patch("cProfile.Profile")
    def test_function_calls_sum_primitive_calls(self, mock_profile_class):
        """function_calls sums cProfile's primitive calls (cc), not all calls (nc)."""
        mock_profile_class.return_value = MagicMock()
        mock_stats = MagicMock()
        # pstats.Stats.stats values are tuples: (cc, nc, tt, ct, callers)
        mock_stats.stats = {
            ("file.py", 1, "func1"): (10, 40, 0.1, 0.1, {}),
            ("file.py", 2, "func2"): (5, 20, 0.05, 0.05, {}),
        }
        with patch("pstats.Stats", return_value=mock_stats):
            profiler = _StepProfiler()
            with profiler.profile_step("test_step", "TestStep"):
                pass
        (profile,) = profiler.steps
        assert profile.function_calls == 15
        assert profile.cprofile_stats is mock_stats

    @pytest.mark.parametrize("fails", [False, True])
    def test_cpu_time_is_the_process_cpu_clock(self, monkeypatch, fails):
        """Deterministic clocks: wall 1, process CPU 2, calling thread 0.1, cProfile 0.7."""

        def clock(*values):
            readings = iter(values)
            return lambda: next(readings)

        monkeypatch.setattr(
            profiler_module,
            "time",
            SimpleNamespace(
                perf_counter=clock(10.0, 11.0),
                process_time=clock(5.0, 7.0),
                thread_time=clock(3.0, 3.1),
            ),
        )
        mock_stats = MagicMock()
        mock_stats.stats = {("f.py", 1, "g"): (3, 3, 0.7, 0.7, {})}
        profiler = _StepProfiler()
        with patch("pstats.Stats", return_value=mock_stats):
            if fails:
                with pytest.raises(RuntimeError):
                    with profiler.profile_step("step", "Step"):
                        raise RuntimeError("step failed")
            else:
                with profiler.profile_step("step", "Step"):
                    pass
        (profile,) = profiler.steps
        assert (profile.wall_time, profile.cpu_time) == (1.0, 2.0)

    def test_profiler_exception_handling(self):
        """Test profiler behavior when step execution raises exception."""
        profiler = _StepProfiler()

        with pytest.raises(ValueError):
            with profiler.profile_step("error_step", "ErrorStep"):
                raise ValueError("Test error")

        # Should still have profile data despite exception
        assert len(profiler.steps) == 1
        profile = profiler.steps[0]
        assert profile.step_name == "error_step"
        assert profile.wall_time > 0


def test_top_functions_are_ranked_by_internal_time():
    stats = MagicMock()
    stats.stats = {
        ("f.py", 1, "many_calls"): (100, 100, 0.1, 0.1, {}),
        ("f.py", 2, "slow"): (1, 1, 1.0, 1.0, {}),
    }
    assert _top_functions(stats, 1) == [("f.py:2(slow)", 1.0, 1)]
