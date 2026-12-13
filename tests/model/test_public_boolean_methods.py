import numpy as np
import pytest

from ngraph.profiling._profiler import _StepProfiler


@pytest.mark.parametrize("raw", ["false", 0, None, [], {}, 10**309, float("inf")])
def test_profiler_flags_refuse_truthiness(raw):
    with pytest.raises(ValueError, match=r"track_memory"):
        _StepProfiler(track_memory=raw)


@pytest.mark.parametrize("raw", [True, False, np.bool_(True), np.bool_(False)])
def test_boolean_profiler_controls(raw):
    p = _StepProfiler(track_memory=raw)
    assert p._track_memory is bool(raw)
