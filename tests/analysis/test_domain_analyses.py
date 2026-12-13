"""Public native analyses preserve grouped endpoints, ownership and exact totals."""

import pytest

import ngraph as ng
import ngraph as t3api
from ngraph import Case, Flow, Outputs
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model.demand import Demand
from tests.controller.helpers import labels, physical_case
from tests.forwarding_inputs import OPTIMIZED
from tests.placement_fixture import network_of
from tests.prepared import direction_name, prepare


@pytest.fixture
def source_destination_network():
    network = network_of(
        (
            ("datacenter1", "router", 100, 1),
            ("datacenter2", "router", 80, 1),
            ("router", "edge1", 120, 1),
            ("router", "edge2", 60, 1),
        )
    )
    return prepare(network, units=UnitsSettings(1))


class TestCapacityAnalysis:
    def test_basic(self, source_destination_network):
        value = CapacityQuery((Flow((0, 1), (2, 3)),), OPTIMIZED).run(
            source_destination_network, workers=1
        )
        assert value.rows == (Flow((0, 1), (2, 3)),)
        assert value.delivered.tolist() == [[180]]

    def test_requested_costs_and_cut(self, source_destination_network):
        value = CapacityQuery((Flow((0, 1), (2, 3)),), OPTIMIZED).run(
            source_destination_network,
            workers=1,
            outputs=Outputs(min_cut=True, cost_distribution=True),
        )
        report = value.outputs.cost_distribution[0, 0]
        assert value.delivered.tolist() == [[180]]
        assert report.kind == "marginal_curve"
        assert [(item.marginal_cost, item.units) for item in report.bins] == [(2, 180)]
        network = source_destination_network.network
        assert {
            (labels(network)[edge.link], direction_name(network, edge))
            for edge in value.outputs.min_cut[0, 0]
        } == {("datacenter1|router|0", "forward"), ("datacenter2|router|0", "forward")}

    def test_pairwise_model(self, source_destination_network):
        query = CapacityQuery(
            tuple(Flow((s,), (t,)) for s in (0, 1) for t in (2, 3)),
            ng.ForwardingModel(ng.ShortestPaths()),
        )
        value = query.run(source_destination_network, workers=2)
        assert value.rows == tuple(query.pairs)
        assert value.delivered.tolist() == [[100, 60, 80, 60]]

    def test_unknown_parameter(self, source_destination_network):
        with pytest.raises(TypeError, match="unexpected keyword argument"):
            CapacityQuery((Flow((0, 1), (2, 3)),), OPTIMIZED, unknown_param=True)
        assert (
            CapacityQuery((Flow((0, 1), (2, 3)),), OPTIMIZED)
            .run(source_destination_network, workers=1)
            .delivered[0, 0]
            == 180
        )


def _placement_prepared(
    network, *, source=(0,), target=(3,), volume=50, identity="stable"
):
    demands = (
        Demand(
            identity,
            volume,
            Flow(source, target),
            forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
        ),
    )
    return prepare(network, demands={"load": demands}, units=UnitsSettings(1))


class TestDemandPlacementAnalysis:
    def test_basic(self, diamond_network):
        prepared = _placement_prepared(diamond_network)
        result = PlacementQuery("load").run(prepared, workers=1)
        assert tuple(result.rows[0].flow.sources) == (0,)
        assert tuple(result.rows[0].flow.destinations) == (3,)
        assert result.requested.tolist() == result.delivered.tolist() == [[50]]
        assert result.reference.tolist() == [50]
        assert result.source_drops.tolist() == [[0]]

    def test_zero_total_demand(self, diamond_network):
        prepared = _placement_prepared(diamond_network, target=(1,), volume=0)
        result = PlacementQuery("load").run(prepared, workers=1)
        assert len(result.rows) == 1
        assert result.requested.tolist() == result.delivered.tolist() == [[0]]
        assert result.reference.tolist() == [0]


class TestPreparedPlacementCalls:
    def test_pairwise_mode(self, diamond_network):
        prepared = _placement_prepared(diamond_network)
        for _ in range(2):
            result = PlacementQuery("load").run(prepared, workers=1)
            assert result.rows[0].demand == "stable"
            assert result.rows[0].branch == ()
            assert result.delivered.tolist() == [[50]]

    def test_combine_mode(self, diamond_network):
        prepared = _placement_prepared(diamond_network, source=(0, 1), target=(2, 3))
        result = PlacementQuery("load").run(prepared, workers=1)
        assert result.delivered.tolist() == [[50]]
        assert tuple(result.rows[0].flow.sources) == (0, 1)
        assert tuple(result.rows[0].flow.destinations) == (2, 3)

    def test_combine_repeated_failure_cases(self, diamond_network):
        prepared = _placement_prepared(diamond_network, source=(0, 1), target=(2, 3))
        for name in ("B", "C"):
            exclusion = physical_case(prepared, nodes=(name,))
            cases = (Case(), exclusion)
            result = PlacementQuery("load").run(prepared, cases=cases, workers=2)
            assert result.cases == cases
            assert tuple(
                diamond_network.node_names[i] for i in result.cases[1].nodes
            ) == (name,)
            assert result.delivered.tolist() == [[50], [50]]


@pytest.fixture
def chain_prepared():
    return prepare(
        network_of((("A", "B", 10, 1), ("B", "C", 10, 2))), units=UnitsSettings(1)
    )
