"""Independent ordered native placements, accounting, masks and cost choices."""

from fractions import Fraction

import pytest

import ngraph as t3api
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.placement_fixture import demand, matrix, named_flows, network_of
from tests.prepared import prepare as t3api_prepare

TE = t3api.ForwardingModel(t3api.CentralizedTE("optimized"))


@pytest.fixture
def multi_source_network():
    return network_of(
        (
            ("S1", "R1", 100, 1),
            ("S2", "R1", 100, 1),
            ("S3", "R1", 100, 1),
            ("R1", "D1", 200, 1),
            ("R1", "D2", 200, 1),
        )
    )


class TestOrderedShortestPlacements:
    def test_single_demand_ecmp(self, diamond_network):
        _, state = matrix(diamond_network, (demand("A", "D", 50),))
        (row,) = state.rows
        assert row.endpoints.sources == ("A",) and row.endpoints.destinations == ("D",)
        assert row.result.delivered == 50 and state.totals.feasible

    def test_multiple_demands_same_source(self, multi_source_network):
        _, state = matrix(
            multi_source_network,
            (demand("S1", "D1", 30), demand("S1", "D2", 30)),
        )
        assert [row.result.delivered for row in state.rows] == [30, 30]
        assert state.totals.delivered_units == 60 and state.totals.feasible

    def test_demands_from_multiple_sources(self, multi_source_network):
        _, state = matrix(
            multi_source_network,
            (
                demand("S1", "D1", 50),
                demand("S2", "D1", 50),
                demand("S3", "D2", 50),
            ),
        )
        assert [row.result.delivered for row in state.rows] == [50, 50, 50]
        assert state.totals.delivered_units == 150 and state.totals.feasible


@pytest.fixture
def constrained_network():
    return network_of(
        (("A", "B", 50, 1), ("B", "D", 50, 1), ("A", "C", 50, 2), ("C", "D", 50, 2))
    )


class TestOrderedController:
    def test_basic_placement(self, constrained_network):
        prepared, state = matrix(
            constrained_network, (demand("A", "D", 40, TE),), details=True
        )
        assert state.rows[0].result.delivered == 40
        assert named_flows(prepared, state.rows[0]) == {
            ("A|B|0", "forward"): 40,
            ("B|D|0", "forward"): 40,
        }

    def test_uses_longer_route_when_cheapest_saturates(self, constrained_network):
        prepared, state = matrix(
            constrained_network, (demand("A", "D", 80, TE),), details=True
        )
        assert state.rows[0].result.delivered == 80
        assert named_flows(prepared, state.rows[0]) == {
            ("A|B|0", "forward"): 50,
            ("B|D|0", "forward"): 50,
            ("A|C|0", "forward"): 30,
            ("C|D|0", "forward"): 30,
        }
        assert [
            (bin.cost, bin.delivered_units)
            for bin in state.rows[0].cost_distribution.bins
        ] == [(2, 50), (4, 30)]

    def test_multiple_demands_same_source(self, constrained_network):
        prepared, state = matrix(
            constrained_network,
            (demand("A", "D", 30, TE), demand("A", "D", 30, TE, priority=1)),
            details=True,
        )
        assert [row.result.delivered for row in state.rows] == [30, 30]
        assert named_flows(prepared, state.rows[1]) == {
            ("A|B|0", "forward"): 20,
            ("B|D|0", "forward"): 20,
            ("A|C|0", "forward"): 10,
            ("C|D|0", "forward"): 10,
        }
        assert state.totals.delivered_units == 60


class TestOrderedEdgeCases:
    def test_unreachable_destination(self):
        _, state = matrix(
            network_of((("A", "B", 100, 1), ("C", "D", 100, 1))),
            (demand("A", "D", 50),),
        )
        assert state.rows[0].result.delivered == 0
        assert (
            state.totals.reference_shortfall_units == 50 and not state.totals.feasible
        )

    def test_zero_demand(self):
        _, state = matrix(network_of((("A", "B", 100, 1),)), (demand("A", "B", 0),))
        assert state.rows[0].result.requested == state.rows[0].result.delivered == 0
        assert state.totals.delivery_ratio == Fraction(1) and state.totals.feasible

    def test_partial_placement_due_to_capacity(self):
        _, state = matrix(network_of((("A", "B", 30, 1),)), (demand("A", "B", 50),))
        assert state.rows[0].result.delivered == 30
        assert state.rows[0].result.unadmitted == 20
        assert state.totals.delivery_ratio == Fraction(3, 5)

    def test_cost_distribution_absent_when_not_requested(self):
        _, state = matrix(network_of((("A", "B", 100, 1),)), (demand("A", "B", 50),))
        assert state.rows[0].result.delivered == 50
        assert state.rows[0].cost_distribution is None

    def test_edge_arrays_absent_when_not_requested(self):
        _, state = matrix(network_of((("A", "B", 100, 1),)), (demand("A", "B", 50),))
        assert state.rows[0].result.delivered == 50
        assert state.rows[0].result.edge_flows is None


@pytest.fixture
def triangle_network():
    return network_of((("A", "B", 100, 1), ("B", "C", 100, 1), ("A", "C", 100, 2)))


class TestOrderedExclusions:
    def test_placement_with_excluded_link(self, triangle_network):
        prepared, state = matrix(
            triangle_network,
            (demand("A", "C", 50),),
            excluded_links=(1,),
            details=True,
        )
        assert state.rows[0].result.delivered == 50
        assert named_flows(prepared, state.rows[0]) == {
            ("A|B|0", "forward"): 50,
            ("B|C|0", "forward"): 50,
        }
        assert [
            (bin.cost, bin.delivered_units)
            for bin in state.rows[0].cost_distribution.bins
        ] == [(2, 50)]

    def test_placement_with_excluded_node(self, triangle_network):
        prepared, state = matrix(
            triangle_network,
            (demand("A", "C", 50),),
            excluded_nodes=("B",),
            details=True,
        )
        assert state.rows[0].result.delivered == 50
        assert named_flows(prepared, state.rows[0]) == {("A|C|0", "forward"): 50}


class TestOrderedCostDistribution:
    def test_cost_distribution_single_tier(self, multi_tier_network):
        _, state = matrix(multi_tier_network, (demand("A", "D", 25),), details=True)
        assert state.rows[0].result.delivered == 25
        assert [
            (bin.cost, bin.delivered_units)
            for bin in state.rows[0].cost_distribution.bins
        ] == [(2, 25)]

    def test_cost_distribution_multiple_tiers_controller(self, multi_tier_network):
        _, state = matrix(multi_tier_network, (demand("A", "D", 50, TE),), details=True)
        assert state.rows[0].result.delivered == 50
        assert [
            (bin.cost, bin.delivered_units)
            for bin in state.rows[0].cost_distribution.bins
        ] == [(2, 30), (4, 20)]


class TestOrderedSharedRoutes:
    def test_controllers_share_the_cheaper_path_by_turns(self):
        network = network_of(
            (
                ("A", "B", 50, 1),
                ("B", "D", 50, 1),
                ("B", "E", 50, 1),
                ("A", "C", 50, 2),
                ("C", "D", 50, 2),
            )
        )
        prepared, state = matrix(
            network,
            (demand("A", "D", 60, TE), demand("A", "E", 30, TE)),
            details=True,
        )
        assert [row.result.delivered for row in state.rows] == [60, 30]
        assert named_flows(prepared, state.rows[0]) == {
            ("A|B|0", "forward"): 33,
            ("B|D|0", "forward"): 33,
            ("A|C|0", "forward"): 27,
            ("C|D|0", "forward"): 27,
        }
        # Each block of three turns uses A–B twice for D and once for E.
        # At 50 the grants through B are 33 and 17. E then uses D–B in reverse.
        assert named_flows(prepared, state.rows[1]) == {
            ("A|B|0", "forward"): 17,
            ("A|C|0", "forward"): 13,
            ("C|D|0", "forward"): 13,
            ("B|D|0", "reverse"): 13,
            ("B|E|0", "forward"): 30,
        }
        assert state.rows[1].result.total_cost == 112


def test_mixed_models_same_endpoints_keep_separate_native_owners():
    network = network_of(
        (("A", "M1", 5, 1), ("M1", "B", 5, 1), ("A", "M2", 5, 1), ("M2", "B", 5, 1))
    )
    _, state = matrix(
        network,
        (
            demand("A", "B", 5, id="d1"),
            demand(
                "A",
                "B",
                5,
                t3api.Mesh(
                    "te-16", 16, t3api.CentralizedTE("optimized", prefer_headroom=True)
                ),
                id="d2",
            ),
            demand("A", "B", 5, TE, id="d3", priority=1),
        ),
    )
    assert [row.id for row in state.rows] == ["d1|0", "d2|0", "d3|0"]
    assert [row.result.delivered for row in state.rows] == [5, 0, 5]
    assert state.rows[1].result.plan.insufficient_resolution
    assert state.totals.delivered_units == 10


def test_distinct_ids_allow_same_model_endpoints_and_priority():
    _, state = matrix(
        network_of((("A", "B", 10, 1),)),
        (
            demand(
                "A",
                "B",
                5,
                t3api.Mesh(
                    "te-16", 16, t3api.CentralizedTE("optimized", prefer_headroom=True)
                ),
                id="p1",
            ),
            demand(
                "A",
                "B",
                5,
                t3api.Mesh(
                    "te-16", 16, t3api.CentralizedTE("optimized", prefer_headroom=True)
                ),
                id="p2",
            ),
        ),
        q=1 / 1024,
    )
    assert [row.id for row in state.rows] == ["p1|0", "p2|0"]
    assert [row.result.delivered for row in state.rows] == [5120, 5120]
    assert state.totals.feasible and state.totals.delivered_units == 10240


@pytest.mark.parametrize(
    "routing", [t3api.ShortestPaths(), t3api.CentralizedTE("optimized")]
)
def test_direct_device_tie_uses_typed_address_and_keeps_caller_indices(routing):
    links = (("s", "m[2]"), ("s", "m[10]"), ("m[2]", "t"), ("m[10]", "t"))
    for names in (("s", "m[2]", "m[10]", "t"), ("s", "m[10]", "m[2]", "t")):
        ids = {name: index for index, name in enumerate(names)}
        s, t, low = (ids[name] for name in ("s", "t", "m[2]"))
        network = Network(
            names,
            [ids[a] for a, _ in links],
            [ids[b] for _, b in links],
            (1,) * 4,
            (1,) * 4,
        )
        flows = t3api.Flow((s,), (t,)), t3api.Flow((s,), (low,))
        rows = (
            Demand("senior", 1, flows[0], t3api.ForwardingModel(routing), 0),
            Demand(
                "junior", 1, flows[1], t3api.ForwardingModel(t3api.ShortestPaths()), 1
            ),
        )
        prepared = t3api_prepare(network, units=UnitsSettings(1), demands={"d": rows})
        flags = t3api.Outputs(edge_flows=True, by_source=True)
        placed = PlacementQuery("d").run(
            prepared,
            cases=(t3api.Case(), t3api.Case(nodes=(low,))),
            outputs=t3api.Outputs(edge_flows=True, by_source=True, forwarding=True),
        )
        assert tuple(row.flow for row in placed.rows) == flows
        assert placed.delivered.tolist() == [[1, 0], [1, 0]]
        assert placed.outputs.edge_flows.links[:, 0, :, 0].tolist() == [
            [1, 0, 1, 0],
            [0, 1, 0, 1],
        ]
        for c, capture in enumerate(placed.outputs.forwarding):
            replay = capture._run(outputs=flags)
            assert replay.delivered.tolist() == [placed.delivered[c].tolist()]
            assert (
                replay.outputs.edge_flows.links[0].tolist()
                == placed.outputs.edge_flows.links[c].tolist()
            )
