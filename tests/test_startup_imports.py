"""Importing the package loads only what a run uses."""

import ast
import subprocess
import sys
from pathlib import Path

import ngraph


def check(code: str) -> None:
    result = subprocess.run(
        [sys.executable, "-B", "-c", code], text=True, capture_output=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "verified"


def test_public_names_load_their_modules_on_first_use_and_keep_identity():
    check(
        """
import sys
import ngraph
loaded = {m for m in sys.modules if m == "ngraph" or m.startswith("ngraph.")}
assert loaded == {"ngraph", "ngraph.logging"}, sorted(loaded)
assert "ngraph.results" not in sys.modules
assert "DirectedLink" in ngraph.__all__ and "DirectedLink" in dir(ngraph)
from ngraph import DirectedLink
from ngraph.model._typed_network import DirectedLink as EngineLink
assert ngraph.DirectedLink is DirectedLink is EngineLink
assert DirectedLink(2, 1).from_ == 1
for name in ("Network", "PathQuery", "SensitivityQuery", "network_stats", "Prepared"):
    assert name not in ngraph.__all__ and not hasattr(ngraph, name), name
assert isinstance(ngraph.__version__, str)
try:
    ngraph.no_such_public_name
except AttributeError as exc:
    assert "no_such_public_name" in str(exc)
else:
    raise AssertionError("unknown public attribute accepted")
print("verified")
"""
    )


def test_programs_and_cost_helpers_stay_unloaded_until_needed():
    check(
        """
import sys
from ngraph import (
    CentralizedTE, Flow, Outputs,
    ForwardingModel, PinnedRoutes, RouteSpec, ShortestPaths,
)
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from ngraph.analysis.units import UnitsSettings
from tests.prepared import prepare
assert "ngraph.analysis.programs" not in sys.modules
assert "ngraph.analysis.costs" not in sys.modules
n = Network(("A", "B"), (0,), (1,), (8,), (1,))
d = Demand("d", 2, Flow((0,), (1,)), ForwardingModel(ShortestPaths()))
p = prepare(n, demands={"d": (d,)}, units=UnitsSettings(1))
assert "ngraph.analysis.programs" not in sys.modules
query = CapacityQuery((Flow((0,), (1,)),), ForwardingModel(CentralizedTE("optimized")))
assert query.run(p, workers=1).delivered[0, 0] == 8
assert PlacementQuery("d").run(p, workers=1).delivered[0, 0] == 2
assert "ngraph.analysis.programs" not in sys.modules
assert "ngraph.analysis.costs" not in sys.modules
costs = query.run(p, workers=1, outputs=Outputs(cost_distribution=True))
assert costs.outputs.cost_distribution[0, 0] is not None
assert "ngraph.analysis.costs" in sys.modules
model = ForwardingModel(PinnedRoutes(("r",)), routes={"r": RouteSpec(nodes=(0, 1))})
compiled = prepare(n, demands={"d": (Demand("d", 2, d.flows, forwarding=model),)})
assert "ngraph.analysis.programs" in sys.modules
assert PlacementQuery("d").run(compiled).delivered[0, 0] > 0
print("verified")
"""
    )


def test_the_three_public_name_declarations_agree():
    """TYPE_CHECKING imports, the lazy-load map and __all__ name the same symbols."""
    source = Path(ngraph.__file__).read_text()
    typed = set()
    for node in ast.parse(source).body:
        if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
            for item in node.body:
                if isinstance(item, ast.ImportFrom):
                    typed |= {alias.asname or alias.name for alias in item.names}
    mapped = set(ngraph._EXPORTS)
    exported = set(ngraph.__all__) - {"__version__"}
    assert typed == mapped == exported
    for name in exported:
        assert getattr(ngraph, name) is not None, name


def test_command_line_help_loads_no_engine():
    """`ngraph --help` and argument errors need no Core, NumPy, YAML or analysis module."""
    check(
        """
import contextlib, io, sys
from ngraph.cli import main
with contextlib.redirect_stdout(io.StringIO()) as help_text:
    try:
        main(["--help"])
    except SystemExit as exc:
        assert exc.code == 0
assert "usage: ngraph" in help_text.getvalue()
for module in ("netgraph_core", "_netgraph_core", "numpy", "yaml"):
    assert module not in sys.modules, module
loaded = sorted(m for m in sys.modules if m == "ngraph" or m.startswith("ngraph."))
assert loaded == ["ngraph", "ngraph.cli", "ngraph.logging"], loaded
print("verified")
"""
    )
