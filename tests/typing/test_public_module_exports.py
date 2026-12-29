"""Supported submodules advertise their importable public boundary."""

import importlib
from fractions import Fraction
from typing import get_args, get_type_hints


def test_public_module_exports_are_explicit_and_resolve_to_the_owned_types():
    import ngraph
    import ngraph.frontend as frontend
    import ngraph.logging as logging
    from ngraph.model._typed_network import DirectedLink

    assert set(ngraph.__all__) == {
        "CallValues",
        "Case",
        "Cells",
        "CentralizedTE",
        "ControllerGroup",
        "DeadCap",
        "DirectedLink",
        "DiscardedShare",
        "DistributedTE",
        "EdgeAmount",
        "EdgeRef",
        "EdgeValues",
        "Elements",
        "ExpansionAccounting",
        "Flow",
        "FlowAnalysis",
        "Forwarding",
        "ForwardingFailure",
        "ForwardingGroup",
        "ForwardingModel",
        "InputError",
        "InputPath",
        "InputTypeError",
        "Leaf",
        "MaxScaleAnalysis",
        "MaxScaleProbe",
        "Mesh",
        "NodeRef",
        "Number",
        "OutputValues",
        "Outputs",
        "PinnedDAG",
        "PinnedRoutes",
        "PlacementAnalysis",
        "PoolHead",
        "Program",
        "RangeRefusal",
        "RouteSpec",
        "ShortestPaths",
        "SourceFlow",
        "SyntheticIngress",
        "Termination",
        "Tunnel",
        "TunnelFlow",
        "TunnelPlan",
        "PairPlan",
        "Unavailable",
        "UnitRangeError",
        "WCMPController",
        "__version__",
    }
    assert set(frontend.__all__) == {
        "LoadSelection",
        "RefusedRoute",
        "SelectedResult",
        "place_tunnels",
        "refused_routes",
        "run",
    }
    assert set(logging.__all__) == {
        "get_logger",
        "setup_root_logger",
        "set_global_log_level",
    }
    from netlab_model import ForwardingFailure

    assert ngraph.DirectedLink is DirectedLink
    assert ngraph.ForwardingFailure is ForwardingFailure
    for module_name in (
        "ngraph",
        "ngraph.frontend",
        "ngraph.logging",
    ):
        module = importlib.import_module(module_name)
        assert len(module.__all__) == len(set(module.__all__))
        assert all(getattr(module, name) is not None for name in module.__all__)


def test_number_and_input_path_are_public():
    import ngraph as ng

    assert get_args(ng.Number) == (int, Fraction, float)
    assert ng.InputPath == tuple[str | int, ...]
    assert get_type_hints(ng.InputError.__init__)["path"] == ng.InputPath
