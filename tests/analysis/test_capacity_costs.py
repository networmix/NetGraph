"""Opt-in native marginal curves and shortest-path delivered-cost reports."""

import ngraph as t3api
from ngraph import Flow, Outputs
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.units import UnitsSettings
from tests.conftest import make_asymmetric_diamond
from tests.forwarding_inputs import OPTIMIZED
from tests.placement_fixture import network_of
from tests.prepared import prepare


def _network(nodes, links):
    return network_of(links, nodes=nodes)


def _capacity(network, source, target, *, config=OPTIMIZED):
    prepared = prepare(network, units=UnitsSettings(1))
    by_name = prepared._topology.node_id_by_name
    query = CapacityQuery((Flow((by_name[source],), (by_name[target],)),), config)
    return query.run(prepared, workers=1, outputs=Outputs(cost_distribution=True))


class TestCostDistributionBasic:
    def test_multi_tier_distribution(self):
        row = _capacity(make_asymmetric_diamond(), "A", "D")
        assert row.delivered[0, 0] == 8
        assert row.outputs.cost_distribution[0, 0].kind == "marginal_curve"
        assert [
            (bin.marginal_cost, bin.units)
            for bin in row.outputs.cost_distribution[0, 0].bins
        ] == [(2, 5), (4, 3)]

    def test_parallel_equal_cost_distribution(self):
        network = _network(
            ("S", "A", "B", "T"),
            (("S", "A", 5, 1), ("A", "T", 5, 1), ("S", "B", 3, 1), ("B", "T", 3, 1)),
        )
        row = _capacity(network, "S", "T")
        assert row.delivered[0, 0] == 8
        assert [
            (bin.marginal_cost, bin.units)
            for bin in row.outputs.cost_distribution[0, 0].bins
        ] == [(2, 8)]

    def test_single_path_distribution(self):
        network = _network(("S", "A", "T"), (("S", "A", 10, 1), ("A", "T", 10, 1)))
        row = _capacity(network, "S", "T")
        assert row.delivered[0, 0] == 10
        assert [
            (bin.marginal_cost, bin.units)
            for bin in row.outputs.cost_distribution[0, 0].bins
        ] == [(2, 10)]


class TestShortestPathModel:
    def test_shortest_path_model_uses_only_cheapest_support(self):
        row = _capacity(
            make_asymmetric_diamond(),
            "A",
            "D",
            config=t3api.ForwardingModel(t3api.ShortestPaths()),
        )
        assert row.delivered[0, 0] == 5
        assert row.outputs.cost_distribution[0, 0].kind == "delivered_by_path_cost"
        assert [
            (bin.cost, bin.physical_path_cost, bin.delivered_units)
            for bin in row.outputs.cost_distribution[0, 0].bins
        ] == [(2, 2, 5)]


class TestPairwiseMode:
    def test_pairwise_mode_distribution(self):
        network = _network(
            ("S1", "S2", "X", "T1", "T2"),
            (
                ("S1", "X", 5, 1),
                ("S2", "X", 3, 2),
                ("X", "T1", 10, 1),
                ("X", "T2", 10, 2),
            ),
        )
        prepared = prepare(network, units=UnitsSettings(1))
        result = CapacityQuery(
            tuple(Flow((s,), (t,)) for s in (0, 1) for t in (2, 3)), OPTIMIZED
        ).run(prepared, workers=2, outputs=Outputs(cost_distribution=True))
        assert [
            (
                tuple(network.node_names[i] for i in pair.sources),
                tuple(network.node_names[i] for i in pair.destinations),
                result.delivered[0, i],
                [
                    (item.marginal_cost, item.units)
                    for item in result.outputs.cost_distribution[0, i].bins
                ],
            )
            for i, pair in enumerate(result.rows)
        ] == [
            (("S1",), ("T1",), 5, [(2, 5)]),
            (("S1",), ("T2",), 5, [(3, 5)]),
            (("S2",), ("T1",), 3, [(3, 3)]),
            (("S2",), ("T2",), 3, [(4, 3)]),
        ]


class TestNativeController:
    def test_unrestricted_controller_uses_all_routes(self):
        row = _capacity(make_asymmetric_diamond(), "A", "D")
        assert row.delivered[0, 0] == 8
        assert sum(bin.units for bin in row.outputs.cost_distribution[0, 0].bins) == 8
        assert (
            sum(
                bin.units * bin.marginal_cost
                for bin in row.outputs.cost_distribution[0, 0].bins
            )
            == 22
        )


class TestEdgeCases:
    def test_no_flow_empty_distribution(self):
        row = _capacity(_network(("A", "B"), ()), "A", "B")
        assert row.delivered[0, 0] == 0
        assert row.outputs.cost_distribution[0, 0].kind == "marginal_curve"
        assert row.outputs.cost_distribution[0, 0].bins == ()

    def test_zero_capacity_path(self):
        network = _network(
            ("A", "B", "C"), (("A", "B", 0, 1), ("B", "C", 10, 1), ("A", "C", 5, 3))
        )
        row = _capacity(network, "A", "C")
        assert row.delivered[0, 0] == 5
        assert [
            (bin.marginal_cost, bin.units)
            for bin in row.outputs.cost_distribution[0, 0].bins
        ] == [(3, 5)]
