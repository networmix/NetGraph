"""Physical inputs normalize before preparation, including NumPy numeric amounts."""

import numpy as np
import pytest

from ngraph import Flow
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from tests.forwarding_inputs import OPTIMIZED
from tests.prepared import prepare


@pytest.mark.parametrize("kind,stored", [(np.int64, int), (np.float32, float)])
def test_numpy_link_capacity_normalizes_at_construction_and_routes(kind, stored):
    network = Network(("s", "t"), (0,), (1,), (kind(10),), (1,))
    assert (
        type(network.link_capacity.tolist()[0][0]) is stored
        and network.link_capacity[0, 0] == 10.0
    )
    prepared = prepare(network, units=UnitsSettings(1))
    result = CapacityQuery((Flow((0,), (1,)),), OPTIMIZED).run(prepared, workers=1)
    # One s-t link: its capacity is both a feasible flow and the source cut.
    assert result.delivered[0, 0] == 10
    assert type(prepared.network.link_capacity.tolist()[0][0]) is stored
    assert Network(("s", "t"), (0,), (1,), (kind(0),), (1,)).link_capacity[0, 0] == 0.0


@pytest.mark.parametrize(
    "bad",
    [True, np.bool_(False), -1, float("nan"), float("inf"), np.float64("inf"), "10"],
)
def test_link_capacity_invalid_physical_input_refuses_at_construction(bad):
    with pytest.raises(
        ValueError, match=r"^link_capacity\[0\]: expected a finite"
    ) as error:
        Network(("s", "t"), (0,), (1,), (bad,), (1,))
    assert str(error.value).endswith(f"got {bad!r}")
    assert (
        Network(("s", "t"), (0,), (1,), (np.float32(10),), (1,)).link_capacity[0, 0]
        == 10.0
    )


@pytest.mark.parametrize("source,target", [("A", "B"), ("B", "A")])
def test_negative_capacity_refusal_identifies_the_link_column(source, target):
    with pytest.raises(ValueError) as error:
        Network((source, target), (0,), (1,), (-1,), (1,))
    assert (
        str(error.value)
        == "link_capacity[0]: expected a finite nonnegative amount, got -1"
    )
    network = Network((source, target), (0,), (1,), (1,), (1,))
    assert (
        network.node_names[0],
        network.node_names[1],
        network.link_capacity[0, 0],
    ) == (
        source,
        target,
        1.0,
    )
