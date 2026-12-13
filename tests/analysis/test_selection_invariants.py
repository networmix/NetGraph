"""Range/input conflicts and direct shared-group membership."""

import ngraph as t3api
from ngraph import Flow
from ngraph.analysis.units import UnitsSettings
from ngraph.model.demand import Demand
from tests.placement_fixture import network_of
from tests.prepared import prepare


def test_static_input_bound_and_range_can_both_be_satisfied():
    links = tuple(
        edge
        for i in range(8)
        for edge in (("A", f"M{i}", 64, 1), (f"M{i}", "D", 64, 1))
    )
    network = network_of((*links, ("X", "Y", 2**59, 1)))
    demand = Demand(
        "d",
        4,
        Flow((0,), (1,)),
        forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
    )
    p = prepare(network, demands={"d": (demand,)}, units=UnitsSettings(precision=0.5))
    report = p.units_report
    # A rate of 4 gives B_in=2; L=12+34=46, Gamma=13.5 and c_min=64
    # give B_split=64/27>2. q=2 fits range as well as both numeric bounds.
    assert report.q == 2 and report.target_met is True
    assert report.limited_by == "input" and report.range_limit is None
    assert report.split_bound.count == 27 / 2
