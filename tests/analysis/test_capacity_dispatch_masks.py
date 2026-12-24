"""A failure of a node or link closes it in each pair of a maximum flow answer."""

import pytest

from ngraph import Case, Flow, Outputs
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from tests.prepared import MaxFlow, prepare


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("cut", [Case(nodes=(0,)), Case(links=(1,))])
def test_a_failure_closes_the_detour_for_every_pair(workers, cut):
    network = Network(("m", "s", "t"), (1, 0, 1), (0, 2, 2), (4, 4, 3), (1, 2, 5))
    pair = Flow((1,), (2,))
    value = MaxFlow((pair, pair)).run(
        prepare(network, units=UnitsSettings(1)),
        cases=(Case(), cut),
        workers=workers,
        outputs=Outputs(edge_flows=True, cost_distribution=True),
    )
    assert value.delivered.tolist() == [[7, 7], [3, 3]]
    assert value.cost.tolist() == [[27, 27], [15, 15]]
    for case, cheap in enumerate((4, 0)):
        for at in range(2):
            loads = value.links("edge_flows")[case, at]
            assert loads.tolist() == [[cheap, 0], [cheap, 0], [3, 0]]
            assert [
                (part.marginal_cost, part.units)
                for part in value.cost_distribution(case, at).bins
            ] == ([(3, 4)] if cheap else []) + [(5, 3)]
