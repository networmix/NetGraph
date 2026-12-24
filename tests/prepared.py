"""Prepared typed networks for direct analysis tests."""

from collections.abc import Mapping, Sequence
from fractions import Fraction
from types import MappingProxyType

import numpy as np

from ngraph._errors import InputTypeError
from ngraph.analysis.capacity import CapacityQuery, max_flows
from ngraph.analysis.cases import Case
from ngraph.analysis.flow_results import Outputs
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


class MaxFlow:
    """Ask the engine for the maximum flow of each pair on an indexed fixture."""

    def __init__(self, pairs):
        self.query = CapacityQuery(pairs)

    def run(self, prepared, *, cases=None, outputs=None, workers=1):
        answers = max_flows(
            prepared,
            self.query,
            (Case(),) if cases is None else cases,
            Outputs() if outputs is None else outputs,
            workers,
        )
        return FlowTable(prepared, self.query.pairs, answers)


class FlowTable:
    """Read the rows of `max_flows` by case and pair."""

    def __init__(self, prepared, pairs, answers):
        self.q, self.pairs = prepared.q, pairs
        self.rows = tuple(rows for rows, _ in answers)
        self.failures = {i: f for i, (_, f) in enumerate(answers) if f is not None}

    @property
    def delivered(self):
        return self.read("delivered", 0)

    def read(self, name, own=None):
        """Give one reading of Core as an array; `own` stands for a pair of equal ends."""
        return self._table(lambda row: getattr(row.result, name), own)

    def cost_distribution(self, case=0, pair=0):
        return self.rows[case][pair].cost_distribution

    @property
    def cost(self):
        return self._table(lambda row: row.total_cost, None)

    def edges(self, name):
        """Give the directions of a cut or boundary."""

        def refs(row):
            values = (
                row.saturated_boundary
                if name == "saturated_boundary"
                else getattr(row.result, name)
            )
            return tuple(row.topology.edge_refs[edge] for edge in values)

        return self._table(refs, None)

    def links(self, name):
        """Give a reading of each direction by case, pair, link and side."""
        return np.array(
            [
                [getattr(row.result, name)[row.topology.link_edges] for row in rows]
                for rows in self.rows
            ]
        )

    def _table(self, read, own):
        values = [
            [own if row is None else read(row) for row in rows] for rows in self.rows
        ]
        table = np.empty((len(values), len(values[0]) if values else 0), dtype=object)
        for at in np.ndindex(table.shape):
            table[at] = values[at[0]][at[1]]
        return table
