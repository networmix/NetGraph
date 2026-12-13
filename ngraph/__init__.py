"""Exact-unit answers to NetLab-Model questions.

Every public name loads its module on first use, so callers import only the modules they use.
"""

from importlib import import_module
from typing import TYPE_CHECKING

from ngraph import logging as _logging  # noqa: F401  (attaches the NullHandler)

__version__ = "0.28.0.dev2"

if TYPE_CHECKING:
    from netlab_model import ForwardingFailure

    from ngraph._errors import InputError, InputPath, InputTypeError, UnitRangeError
    from ngraph.analysis.cases import Case, Elements
    from ngraph.analysis.flow_results import (
        CallValues,
        CapacityAnalysis,
        Cells,
        DeadCap,
        EdgeAmount,
        EdgeValues,
        FlowAnalysis,
        NodeRef,
        Outputs,
        OutputValues,
        PlacementAnalysis,
        Program,
        SourceFlow,
        Tunnel,
        TunnelFlow,
        TunnelPlan,
        Unavailable,
    )
    from ngraph.analysis.placement import Forwarding
    from ngraph.model._typed_network import (
        DirectedLink,
        EdgeRef,
        SyntheticIngress,
    )
    from ngraph.model.demand import (
        CentralizedTE,
        ControllerGroup,
        DistributedTE,
        Flow,
        ForwardingGroup,
        ForwardingModel,
        Mesh,
        PinnedDAG,
        PinnedRoutes,
        RouteSpec,
        ShortestPaths,
        WCMPController,
    )
    from ngraph.results import (
        DiscardedShare,
        ExpansionAccounting,
        Leaf,
        MaxScaleAnalysis,
        MaxScaleProbe,
        PoolHead,
        RangeRefusal,
        Termination,
    )
    from ngraph.utils.values import Number

_MODULES = {
    "netlab_model": "ForwardingFailure",
    "ngraph.analysis.cases": "Case Elements",
    "ngraph.analysis.flow_results": (
        "CallValues CapacityAnalysis Cells DeadCap EdgeAmount EdgeValues FlowAnalysis NodeRef Outputs OutputValues "
        "PlacementAnalysis Program SourceFlow Tunnel TunnelFlow TunnelPlan Unavailable"
    ),
    "ngraph.analysis.placement": "Forwarding",
    "ngraph._errors": "InputError InputPath InputTypeError UnitRangeError",
    "ngraph.utils.values": "Number",
    "ngraph.model.demand": (
        "CentralizedTE ControllerGroup DistributedTE Flow ForwardingGroup ForwardingModel "
        "Mesh PinnedDAG PinnedRoutes RouteSpec ShortestPaths WCMPController"
    ),
    "ngraph.model._typed_network": "DirectedLink EdgeRef SyntheticIngress",
    "ngraph.results": (
        "DiscardedShare ExpansionAccounting Leaf "
        "MaxScaleAnalysis MaxScaleProbe PoolHead RangeRefusal Termination"
    ),
}
_EXPORTS = {
    name: module for module, names in _MODULES.items() for name in names.split()
}


def __getattr__(name):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_EXPORTS))


__all__ = [
    "CallValues",
    "DeadCap",
    "Cells",
    "EdgeAmount",
    "EdgeValues",
    "FlowAnalysis",
    "Forwarding",
    "ForwardingFailure",
    "NodeRef",
    "Outputs",
    "OutputValues",
    "Program",
    "SourceFlow",
    "Tunnel",
    "TunnelFlow",
    "TunnelPlan",
    "Unavailable",
    "CapacityAnalysis",
    "Case",
    "CentralizedTE",
    "DistributedTE",
    "Mesh",
    "ControllerGroup",
    "DirectedLink",
    "DiscardedShare",
    "EdgeRef",
    "Elements",
    "ExpansionAccounting",
    "Flow",
    "ForwardingGroup",
    "ForwardingModel",
    "InputError",
    "InputPath",
    "InputTypeError",
    "Leaf",
    "MaxScaleAnalysis",
    "MaxScaleProbe",
    "Number",
    "PinnedDAG",
    "PinnedRoutes",
    "PlacementAnalysis",
    "PoolHead",
    "RangeRefusal",
    "RouteSpec",
    "ShortestPaths",
    "SyntheticIngress",
    "Termination",
    "UnitRangeError",
    "WCMPController",
    "__version__",
]
