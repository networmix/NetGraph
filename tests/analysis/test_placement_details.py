"""Native requested arrays and physical cost bins describe carried traffic."""

import ngraph as t3api
from ngraph import Flow, Outputs
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.controller.helpers import labels
from tests.prepared import direction_name, prepare


def test_placement_requested_costs_and_edges():
    network = Network(
        ("A", "B", "C", "D"),
        (0, 1, 0, 2),
        (1, 3, 2, 3),
        (100, 100, 100, 100),
        (1, 1, 2, 2),
    )
    prepared = prepare(
        network,
        demands={
            "load": (
                Demand(
                    "d",
                    150,
                    Flow((0,), (3,)),
                    forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
                ),
            )
        },
        units=UnitsSettings(1),
    )
    from tests.placement_fixture import placement_readings

    query = PlacementQuery("load")
    analysis = query.run(
        prepared,
        workers=1,
        outputs=Outputs(edge_flows=True, cost_distribution=True, drops_by_edge=True),
    )
    (row,) = placement_readings(prepared, "load", analysis).rows
    assert row.result.requested == 150 and row.result.delivered == 100
    assert row.result.unadmitted == 50 and row.result.source_drops == 0
    assert [
        (bin.cost, bin.physical_path_cost, bin.delivered_units)
        for bin in row.cost_distribution.bins
    ] == [(2, 2, 100)]
    actual = {
        (labels(network)[ref.link], direction_name(network, ref)): int(units)
        for ref, units in zip(
            prepared._topology.edge_refs, row.result.edge_flows, strict=True
        )
        if units
    }
    assert actual == {("A|B|0", "forward"): 100, ("B|D|0", "forward"): 100}
    assert (
        sum(bin.delivered_units for bin in row.cost_distribution.bins)
        == row.result.delivered
    )
    default = query.run(prepared, workers=1)
    assert default.outputs.cost_distribution is default.outputs.edge_flows is None
