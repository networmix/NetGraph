"""Supported submodules advertise their importable public boundary."""

import importlib
from fractions import Fraction
from typing import get_args, get_type_hints

import pytest


def test_public_module_exports_are_explicit_and_resolve_to_the_owned_types():
    import ngraph
    import ngraph.frontend as frontend
    import ngraph.logging as logging
    import ngraph.model as model
    import ngraph.profiling as profiling
    from ngraph.model._typed_network import DirectedLink

    assert set(frontend.__all__) == {"available_capacities", "place_tunnels", "run"}
    assert set(logging.__all__) == {
        "get_logger",
        "setup_root_logger",
        "set_global_log_level",
    }
    from netlab_model import ForwardingFailure

    assert ngraph.DirectedLink is DirectedLink
    assert ngraph.ForwardingFailure is ForwardingFailure
    internal = {
        "Network",
        "RoutingDomain",
        "Demand",
        "Split",
        "Unplaced",
        "UnitsSettings",
        "Workers",
        "Prepared",
        "Roster",
        "UnitsReport",
        "PreparationScope",
        "InputConstraint",
        "RangeConstraint",
        "SplitCountConstraint",
        "WeightApproximation",
        "TableReport",
        "ProgrammedRouter",
        "MemberWeight",
        "SourceWeight",
        "Endpoints",
        "PoolMetadata",
    }
    assert not internal.intersection(ngraph.__all__)
    for name in internal:
        assert not hasattr(ngraph, name), name
    for name in (
        "Network",
        "DirectedLink",
        "RoutingDomain",
        "SyntheticIngress",
        "EdgeRef",
    ):
        assert not hasattr(model, name)
    for name in (
        "PerformanceProfiler",
        "PerformanceReporter",
        "ProfileResults",
        "StepProfile",
    ):
        assert not hasattr(profiling, name)
    for module_name in (
        "ngraph",
        "ngraph.frontend",
        "ngraph.logging",
    ):
        module = importlib.import_module(module_name)
        assert len(module.__all__) == len(set(module.__all__))
        assert all(getattr(module, name) is not None for name in module.__all__)


def test_number_and_input_path_are_public_without_an_old_number_alias():
    import ngraph as ng

    assert get_args(ng.Number) == (int, Fraction, float)
    assert ng.InputPath == tuple[str | int, ...]
    assert get_type_hints(ng.InputError.__init__)["path"] == ng.InputPath
    old_name = "PhysicalAmount"
    assert old_name not in ng.__all__
    with pytest.raises(AttributeError):
        getattr(ng, old_name)
