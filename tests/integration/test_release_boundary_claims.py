"""Release notes describe observable equal-source and nested-group behavior."""

import netgraph_core as core
import pytest

from ngraph import Flow, Outputs
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import declared
from tests.prepared import prepare


@pytest.mark.parametrize("q", [1, 1 / 1024])
@pytest.mark.parametrize("caps", [(5, 0), (0, 5), (5, 5)])
def test_equal_sources_report_traffic_on_the_live_directions(q, caps):
    n = Network(("a", "b", "t"), (0, 1), (2, 2), (caps[0], caps[1]), (1, 1))
    model = core.FlowPolicyConfig(routing=core.ShortestPaths())
    d = Demand("d", 10, Flow((0, 1), (2,)), forwarding=declared(model))
    p = prepare(n, demands={"d": (d,)}, units=UnitsSettings(q))
    result = PlacementQuery("d").run(p, workers=1, outputs=Outputs(by_source=True))
    # One live source fills its five units, or two live sources share all ten.
    expected = [int(amount / q) for amount in caps]
    assert result.delivered.tolist() == [[sum(expected)]]
    assert [source.delivered for source in result.outputs.by_source[0, 0]] == expected
