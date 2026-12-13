"""Independent integer-flow/minimum-cost oracle for every converged case."""

import pytest
from netlab_model import DeliveredByPathCost

import ngraph as t3api
from ngraph import Case, Flow, Outputs
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model.demand import Demand
from tests.controller.helpers import labels, physical_case
from tests.flow_oracle import EDGES, enumerate_optimum
from tests.forwarding_inputs import declared
from tests.placement_fixture import network_of, placement_readings
from tests.prepared import direction_name, prepare


def context(preset):
    network = network_of((("a", "b", 2, 1), ("b", "t", 2, 2), ("a", "t", 3, 5)))
    demands = tuple(
        Demand(
            f"load|{i}",
            volume,
            Flow((0,), (2,)),
            forwarding=declared(preset),
            priority=i,
        )
        for i, volume in enumerate((4, 3))
    )
    prepared = prepare(network, demands={"load": demands}, units=UnitsSettings(1))
    return prepared, "load"


@pytest.mark.parametrize(
    "preset,totals",
    [
        (
            t3api.ForwardingModel(t3api.CentralizedTE("optimized")),
            {(): (4, 1), ("b",): (3, 0), ("a|t|0",): (2, 0)},
        ),
        (
            t3api.ForwardingModel(t3api.ShortestPaths(allocation="optimized")),
            {(): (2, 0), ("b",): (3, 0), ("a|t|0",): (2, 0)},
        ),
    ],
)
def test_each_case_uses_its_own_mask_and_native_support_with_minimum_cost(
    preset, totals
):
    prepared, demands = context(preset)
    query = PlacementQuery(demands)
    analysis = query.run(
        prepared,
        cases=(
            Case(),
            physical_case(prepared, nodes=("b",)),
            physical_case(prepared, links=("a|t|0",)),
        ),
        workers=2,
        outputs=Outputs(
            edge_flows=True,
            min_cut=True,
            by_source=True,
            cost=True,
            cost_distribution=True,
            drops_by_edge=True,
        ),
    )
    assert len(analysis.cases) == 3
    seen = set()
    for i, case in enumerate(analysis.cases):
        nodes = tuple(prepared.network.node_names[n] for n in case.nodes)
        links = tuple(labels(prepared.network)[int(link)] for link in case.links)
        key = nodes or links
        seen.add(key)
        state = placement_readings(prepared, demands, analysis, i)
        assert tuple(row.result.delivered for row in state.rows) == totals[key]
        residual = [capacity for _, _, _, _, capacity, _ in EDGES]
        for row, request in zip(state.rows, (4, 3), strict=True):
            expected_value, expected_cost, expected_vector = enumerate_optimum(
                request,
                residual,
                nodes,
                links,
                preset
                == t3api.ForwardingModel(t3api.ShortestPaths(allocation="optimized")),
            )
            result = row.result
            assert result.delivered == expected_value
            assert result.total_cost == expected_cost
            actual = {
                (
                    labels(prepared.network)[ref.link],
                    direction_name(prepared.network, ref),
                ): int(flow)
                for ref, flow in zip(
                    prepared._topology.edge_refs, result.edge_flows, strict=True
                )
            }
            assert (
                tuple(actual[(link, direction)] for link, direction, *_ in EDGES)
                == expected_vector
            )
            assert result.source_drops == 0 and result.edge_drops == []
            assert result.unadmitted == request - expected_value
            assert (
                result.requested == request and row.reference_request_units == request
            )
            assert result.by_source[0].delivered == expected_value
            assert isinstance(row.cost_distribution, DeliveredByPathCost)
            if preset == t3api.ForwardingModel(
                t3api.ShortestPaths(allocation="optimized")
            ):
                assert result.min_cut is None
            residual = [
                remaining - used
                for remaining, used in zip(residual, expected_vector, strict=True)
            ]
        assert state.totals.delivered_units == sum(totals[key])
        assert state.totals.reference_request_units == 7
        assert state.totals.reference_shortfall_units == 7 - sum(totals[key])
    assert seen == {(), ("b",), ("a|t|0",)}
    # A separate baseline after failed cases detects an escaped working ledger.
    repeated = query.run(prepared, outputs=Outputs(edge_flows=True))
    assert tuple(repeated.delivered[0]) == totals[()]
