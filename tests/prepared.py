"""Prepared typed networks for direct analysis tests."""

from collections.abc import Mapping, Sequence
from fractions import Fraction
from types import MappingProxyType

from ngraph._errors import InputTypeError
from ngraph.analysis.preparation import _prepare_columns
from ngraph.analysis.topology import _ColumnInput, _compile_columns
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand

_DEFAULT_UNITS = UnitsSettings()


def prepare(
    network: Network,
    *,
    demands: Mapping[str, Sequence[Demand]] = MappingProxyType({}),
    queries=(),
    units: UnitsSettings = _DEFAULT_UNITS,
):
    """Prepare a column fixture through the engine's model preparation path."""
    if not isinstance(network, Network):
        raise InputTypeError(("network",), "expected Network", network)
    return _prepare_columns(_ColumnInput(network), units, demands, queries)


def link_columns(rows):
    """Transpose a test fixture's row-shaped data into four input columns."""
    return tuple(zip(*rows, strict=True)) or ((), (), (), ())


def direction_name(network, ref):
    """Label a direction as forward or reverse relative to the link endpoints."""
    assert ref.from_ in (network.link_source[ref.link], network.link_target[ref.link])
    return "forward" if ref.from_ == network.link_source[ref.link] else "reverse"


def prepare_network(network, q=1, *, excluded_nodes=(), excluded_links=(), **planned):
    units = planned.pop("units", UnitsSettings(q))
    if not excluded_nodes and not excluded_links:
        return prepare(network, units=units, **planned)
    # Exercise fixed exclusions provided by the model bridge.
    columns = _ColumnInput(
        network,
        excluded_nodes=tuple(excluded_nodes),
        excluded_links=tuple(excluded_links),
    )
    return _prepare_columns(
        columns,
        units,
        planned.pop("demands", {}),
        planned.pop("queries", ()),
        **planned,
    )


def native_topology(network, q, ingresses=()):
    """Build an explicit native graph for graph and solver unit tests."""
    return _compile_columns(_ColumnInput(network), q, ingresses)


def prepare_request(request):
    """Expose the bridge's prepared graph to bridge unit tests."""
    from ngraph.frontend._bridge import _prepare

    return _prepare(request)[0]


def physical_statistics(network):
    """Call the inspection calculation on the typed network's physical columns."""
    from ngraph.frontend._statistics import _statistics

    return _statistics(
        range(len(network.node_names)),
        zip(
            network.link_source.tolist(),
            network.link_target.tolist(),
            network.link_capacity.tolist(),
            network.link_metric.tolist(),
            strict=True,
        ),
    )


def run_scale(
    query,
    prepared,
    *,
    cases=None,
    resolution=Fraction(1, 100),
    up_to=None,
    outputs=None,
    probe_results=False,
    workers=1,
):
    """Run the same search used by the model bridge on an indexed fixture."""
    from ngraph.analysis.cases import Case
    from ngraph.analysis.flow_results import _DEFAULT_OUTPUTS
    from ngraph.analysis.max_scale import _run_searches

    return _run_searches(
        query,
        prepared,
        (Case(),) if cases is None else cases,
        resolution,
        up_to,
        _DEFAULT_OUTPUTS if outputs is None else outputs,
        probe_results,
        workers,
    )
