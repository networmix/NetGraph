"""Nominal disabled components and sampled exclusions share one native mask."""

import pytest

from ngraph import Flow, Outputs
from ngraph.analysis.capacity import CapacityQuery
from ngraph.model._typed_network import Network
from tests.conftest import make_asymmetric_diamond
from tests.controller.helpers import physical_case
from tests.forwarding_inputs import OPTIMIZED
from tests.prepared import link_columns, prepare_network


def _prepare(network, **exclusions):
    return prepare_network(network, **exclusions)


def _pair(prepared, source, target):
    by_name = prepared._topology.node_id_by_name
    return Flow((by_name[source],), (by_name[target],))


def _result(prepared, *, nodes=(), links=(), costs=False, source="A", target="D"):
    case = physical_case(prepared, links=links, nodes=nodes)
    return CapacityQuery((_pair(prepared, source, target),), OPTIMIZED).run(
        prepared, cases=(case,), workers=1, outputs=Outputs(cost_distribution=costs)
    )


class TestDisabledNodes:
    @pytest.mark.parametrize("reuse", [False, True])
    def test_disabled_node_blocks_path(self, reuse):
        network = make_asymmetric_diamond()
        prepared = _prepare(network, excluded_nodes=(1,))
        assert _result(prepared).delivered[0, 0] == 3
        assert (
            _result(
                prepared if reuse else _prepare(network, excluded_nodes=(1,))
            ).delivered[0, 0]
            == 3
        )

    def test_disabled_node_in_only_path_yields_zero_flow(self):
        nodes = ("A", "B", "C")
        wires = ((0, 1, 10, 1), (1, 2, 10, 1))
        assert (
            _result(
                _prepare(Network(nodes, *link_columns(wires)), excluded_nodes=(1,)),
                target="C",
            ).delivered[0, 0]
            == 0
        )
        assert (
            _result(
                _prepare(Network(nodes, *link_columns(wires))), target="C"
            ).delivered[0, 0]
            == 10
        )

    def test_costs_respect_disabled_node(self):
        row = _result(
            _prepare(make_asymmetric_diamond(), excluded_nodes=(1,)), costs=True
        )
        assert row.delivered[0, 0] == 3
        assert [
            (bin.marginal_cost, bin.units)
            for bin in row.outputs.cost_distribution[0, 0].bins
        ] == [(4, 3)]


class TestDisabledLinks:
    @pytest.mark.parametrize("reuse", [False, True])
    def test_disabled_link_blocks_path(self, reuse):
        network = make_asymmetric_diamond()
        prepared = _prepare(network, excluded_links=(0,))
        assert _result(prepared).delivered[0, 0] == 3
        assert (
            _result(
                prepared if reuse else _prepare(network, excluded_links=(0,))
            ).delivered[0, 0]
            == 3
        )

    def test_disabled_link_in_only_path_yields_zero_flow(self):
        nodes = ("A", "B")
        wires = ((0, 1, 10, 1),)
        assert (
            _result(
                _prepare(Network(nodes, *link_columns(wires)), excluded_links=(0,)),
                target="B",
            ).delivered[0, 0]
            == 0
        )
        assert (
            _result(
                _prepare(Network(nodes, *link_columns(wires))), target="B"
            ).delivered[0, 0]
            == 10
        )

    def test_costs_respect_disabled_link(self):
        row = _result(
            _prepare(make_asymmetric_diamond(), excluded_links=(0,)), costs=True
        )
        assert row.delivered[0, 0] == 3
        assert [
            (bin.marginal_cost, bin.units)
            for bin in row.outputs.cost_distribution[0, 0].bins
        ] == [(4, 3)]


class TestCombinedExclusions:
    def test_disabled_node_plus_explicit_node_exclusion(self):
        prepared = _prepare(make_asymmetric_diamond(), excluded_nodes=(1,))
        assert _result(prepared, nodes=("C",)).delivered[0, 0] == 0
        assert _result(prepared).delivered[0, 0] == 3

    def test_disabled_link_plus_explicit_link_exclusion(self):
        prepared = _prepare(make_asymmetric_diamond(), excluded_links=(0,))
        assert _result(prepared, links=("A|C|0",)).delivered[0, 0] == 0
        assert _result(prepared).delivered[0, 0] == 3

    def test_explicit_exclusion_without_disabled_topology(self):
        prepared = _prepare(make_asymmetric_diamond())
        assert _result(prepared, nodes=("B",)).delivered[0, 0] == 3
        assert _result(prepared).delivered[0, 0] == 8


class TestNominalTopology:
    def test_no_disabled_topology_full_flow(self):
        assert _result(_prepare(make_asymmetric_diamond())).delivered[0, 0] == 8


class TestPairwiseMode:
    def test_disabled_node_pairwise_mode(self):
        network = Network(
            ("S1", "S2", "M", "T1", "T2"),
            (0, 1, 2, 2),
            (2, 2, 3, 4),
            (5, 5, 5, 5),
            (1, 1, 1, 1),
        )
        value = CapacityQuery((Flow((0,), (3,)), Flow((0,), (4,))), OPTIMIZED).run(
            _prepare(network, excluded_nodes=(1,)), workers=2
        )
        assert value.rows == (Flow((0,), (3,)), Flow((0,), (4,)))
        assert value.delivered.tolist() == [[5, 5]]


class TestPreparedReuse:
    def test_multiple_exclusion_scenarios(self):
        prepared = _prepare(make_asymmetric_diamond())
        assert [
            _result(prepared, nodes=nodes).delivered[0, 0]
            for nodes in (
                (),
                ("B",),
                ("C",),
                ("B", "C"),
                (),
            )
        ] == [8, 3, 5, 0, 8]
