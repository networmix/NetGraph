"""Path-cost reports of placement use delivered traffic."""

import pytest

import ngraph as t3api
from ngraph import Flow, Outputs
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.prepared import prepare


@pytest.mark.parametrize(
    ("admission", "delivered"),
    # Of the offered 4 and 4, equal sources without loss stop at 3 and 3.
    [("controlled", (3, 3)), ("none", (3, 4))],
)
def test_shortest_sources_have_distinct_exact_cost_bins(admission, delivered):
    network = Network(("a", "b", "t"), (0, 1), (2, 2), (3, 4), (2, 5))
    model = t3api.ForwardingModel(t3api.ShortestPaths(), admission=admission)
    demand = Demand("d", 8, Flow((0, 1), (2,)), forwarding=model)
    prepared = prepare(network, units=UnitsSettings(1), demands={"load": (demand,)})
    result = PlacementQuery("load").run(
        prepared, outputs=Outputs(cost_distribution=True)
    )
    report = result.outputs.cost_distribution[0, 0]
    assert report.cost_domain == "physical_network"
    assert [
        (row.cost, row.physical_path_cost, row.delivered_units) for row in report.bins
    ] == [(2, 2, delivered[0]), (5, 5, delivered[1])]
