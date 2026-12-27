"""What a tunnel head does with an LSP that fails on its own link or beyond it."""

import pytest

import ngraph as ng
from ngraph._errors import InputError
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.prepared import prepare

# Three disjoint paths from A to T, through P, Q and R. The first link of each
# is even: 0, 2 and 4. An LSP on each carries 10 of the 30 units.
OWN = (0,)
FURTHER = (1,)
BOTH = (0, 3)
EVERY_OWN = (0, 2, 4)
EVERY_FURTHER = (1, 3, 5)


def replay(cut, repair, switch, admission):
    net = Network(
        ("A", "P", "Q", "R", "T"),
        (0, 1, 0, 2, 0, 3),
        (1, 4, 2, 4, 3, 4),
        (30,) * 6,
        (1,) * 6,
        node_local_repair=(repair,) + (False,) * 4,
        node_switchover=(switch,) + (False,) * 4,
    )
    mesh = ng.Mesh(
        "m", 3, ng.CentralizedTE("equal", prefer_headroom=True), admission=admission
    )
    prepared = prepare(
        net,
        demands={"d": (Demand("d", 30, ng.Flow((0,), (4,)), mesh),)},
        units=UnitsSettings(1),
    )
    source = PlacementQuery("d").run(prepared, outputs=ng.Outputs(forwarding=True))
    return source.outputs.forwarding[0]._run(
        cases=(ng.Case(links=cut),),
        outputs=ng.Outputs(by_tunnel=True, by_source=True),
    )


def amounts(result):
    return (
        int(result.delivered[0, 0]),
        int(result.source_drops[0, 0]),
        int(result.edge_drops[0, 0]),
    )


ANSWERS = [
    # cut, local repair, switchover, (delivered, dropped at the head, at a break)
    (OWN, False, False, (20, 0, 10)),
    (OWN, True, False, (30, 0, 0)),
    (OWN, False, True, (20, 0, 10)),
    (OWN, True, True, (30, 0, 0)),
    (FURTHER, False, False, (20, 0, 10)),
    (FURTHER, True, False, (20, 0, 10)),
    (FURTHER, False, True, (30, 0, 0)),
    (FURTHER, True, True, (30, 0, 0)),
    (BOTH, False, False, (10, 0, 20)),
    # The head sees its own link only: the 10 units split over the broken LSP
    # through Q and the live one through R.
    (BOTH, True, False, (15, 0, 15)),
    # The LSP through P keeps its share and loses it on the failed link.
    (BOTH, False, True, (20, 0, 10)),
    (BOTH, True, True, (30, 0, 0)),
    (EVERY_OWN, True, True, (0, 0, 30)),
    (EVERY_FURTHER, True, False, (0, 0, 30)),
    (EVERY_FURTHER, True, True, (0, 30, 0)),
]


@pytest.mark.parametrize("admission", ["controlled", "none"])
@pytest.mark.parametrize(("cut", "repair", "switch", "expected"), ANSWERS)
def test_a_head_repairs_its_own_link_and_switches_over_the_rest(
    cut, repair, switch, expected, admission
):
    assert amounts(replay(cut, repair, switch, admission)) == expected


@pytest.mark.parametrize("admission", ["controlled", "none"])
def test_demands_share_the_lsps_that_are_left_in_one_sequence(admission):
    net = Network(
        ("A", "P", "Q", "R", "T"),
        (0, 1, 0, 2, 0, 3),
        (1, 4, 2, 4, 3, 4),
        (4,) * 6,
        (1,) * 6,
        node_local_repair=(True,) + (False,) * 4,
        node_switchover=(False,) * 5,
    )
    mesh = ng.Mesh(
        "m", 3, ng.CentralizedTE("equal", prefer_headroom=True), admission=admission
    )
    flow = ng.Flow((0,), (4,))
    demands = tuple(Demand(f"d{rate}", rate, flow, mesh) for rate in (1, 3))
    prepared = prepare(net, demands={"d": demands}, units=UnitsSettings(1))
    source = PlacementQuery("d").run(prepared, outputs=ng.Outputs(forwarding=True))
    result = source.outputs.forwarding[0]._run(
        cases=(ng.Case(links=OWN),), outputs=ng.Outputs(by_tunnel=True)
    )
    # Two LSPs are left. The three units of d3 are numbers 1, 2 and 3 of the four.
    assert [sorted(t.assigned for t in row) for row in result.outputs.by_tunnel[0]] == [
        [0, 0, 1],
        [0, 1, 2],
    ]


@pytest.mark.parametrize("admission", ["controlled", "none"])
@pytest.mark.parametrize(
    ("cut", "repair", "switch", "key"),
    [
        (OWN, None, True, "node_local_repair"),
        (FURTHER, True, None, "node_switchover"),
    ],
)
def test_only_the_fact_the_failure_calls_for_is_required(
    cut, repair, switch, key, admission
):
    with pytest.raises(InputError) as error:
        replay(cut, repair, switch, admission)
    assert error.value.path == ("network", key, 0)
    given = (True, None) if key == "node_local_repair" else (None, True)
    assert amounts(replay(cut, *given, admission)) == (30, 0, 0)
