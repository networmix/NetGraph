"""Capacity uses case and pair axes and keeps the selected offer semantics."""

from fractions import Fraction

import ngraph as ng
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.prepared import MaxFlow
from tests.prepared import prepare as ng_prepare


def two_links(*, capacity=(2, 10), repair=False, switch=False):
    return ng_prepare(
        Network(
            ("A", "B"),
            (0, 0),
            (1, 1),
            capacity,
            (1, 1),
            node_local_repair=(repair, False),
            node_switchover=(switch, False),
        ),
        units=UnitsSettings(1),
    )


def test_arrays_and_independent_cases():
    prep = two_links()
    pairs = (ng.Flow((0,), (0,)), ng.Flow((0,), (1,)))
    query = MaxFlow(pairs)
    cases = (ng.Case(), ng.Case(links=(1,)))
    result = query.run(prep, cases=cases, outputs=ng.Outputs(min_cut=True))
    assert [row[0] for row in result.rows] == [None, None]
    assert result.delivered.tolist() == [[0, 12], [0, 2]]
    assert result.edges("min_cut")[0, 1] == (
        ng.DirectedLink(0, 0),
        ng.DirectedLink(1, 0),
    )
    assert query.run(prep, cases=()).rows == ()


def test_fractional_minimum_must_fit_the_available_path():
    network = Network(("S", "B", "T"), (0, 1, 0), (1, 2, 2), (2, 2, 10), (1, 1, 5))
    for minimum, expected in (
        (2, [[2, 0], [2, 0], [0, 0]]),
        (Fraction(21, 10), [[0, 0], [0, 0], [2, 0]]),
    ):
        mesh = ng.Mesh("m", 1, ng.DistributedTE(min_unreserved_bandwidth=minimum))
        demand = Demand("d", 2, ng.Flow((0,), (2,)), mesh)
        p = ng_prepare(network, demands={"d": (demand,)}, units=UnitsSettings(1))
        result = PlacementQuery("d").run(
            p, workers=1, outputs=ng.Outputs(edge_flows=True)
        )
        assert result.requested.tolist() == result.delivered.tolist() == [[2]]
        assert result.outputs.edge_flows.links[0, 0].tolist() == expected
