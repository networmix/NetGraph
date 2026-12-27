"""Calculate how much traffic a network carries and how much its routing delivers.

Questions come from NetLab-Model. ``ngraph.frontend.run`` answers them, and this
package holds the types of its options and results. Each name loads its module on
first use, so a program imports only the modules that it needs.
"""

from importlib import import_module
from typing import TYPE_CHECKING

from ngraph import logging as _logging  # noqa: F401  (attaches the NullHandler)

__version__ = "0.30.0"

if TYPE_CHECKING:
    from netlab_model import ForwardingFailure

    from ngraph._errors import InputError, InputPath, InputTypeError, UnitRangeError
    from ngraph.analysis.cases import Case, Elements
    from ngraph.analysis.flow_results import (
        CallValues,
        Cells,
        DeadCap,
        EdgeAmount,
        EdgeValues,
        FlowAnalysis,
        NodeRef,
        Outputs,
        OutputValues,
        PairPlan,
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
        "CallValues Cells DeadCap EdgeAmount EdgeValues FlowAnalysis NodeRef Outputs OutputValues "
        "PairPlan PlacementAnalysis Program SourceFlow Tunnel TunnelFlow TunnelPlan "
        "Unavailable"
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
    "PairPlan",
    "Unavailable",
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
