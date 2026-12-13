"""Weight approximations in the units report, faults while tables are built, workers."""

from fractions import Fraction

import pytest

import ngraph as t3api
import ngraph.analysis.controller as controller
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.results import WeightApproximation
from tests.controller.helpers import (
    controller_inputs,
    delivered,
    demand,
    plain_network,
    table,
    tree,
)
from tests.controller.test_tables import FIXTURE_LINKS, fixture, native_report
from tests.prepared import run_scale

L = 1 << 62
TINY = (
    Fraction(1, 2**70)  # 2^-70: exact weights [2^70, 1] reach the native bound
)
SMALL = Fraction(1, 2**60)  # 2^-60: exact weights [2^60, 1] stay below it
ERROR = Fraction((1 << 70) - L + 2, L - 1)


def controller_fixture(share):
    return controller_inputs(
        FIXTURE_LINKS,
        "^(A|B)[12]$",
        "^DC_",
        (),
        sets={"ebb": (demand("^DC_A$", "^DC_B$", 100, id="dc"),)},
        scope="group",
        trees={
            "ingress": tree(
                "DC_A", (1, [(1, "DC_A|A1|0")]), (share, [(1, "DC_A|A2|0")])
            )
        },
        q=1 / 64,
    )


def test_an_approximation_travels_from_preparation_to_every_report():
    result = controller_fixture(TINY).prepare()
    control = controller_fixture(SMALL).prepare()
    entry = WeightApproximation(("controller", "ebb", "DC_B", "router", "DC_A"), ERROR)
    placed = PlacementQuery("ebb").run(result, workers=1)
    (measured,) = run_scale(MaxScaleQuery("ebb"), result)
    assert placed._prepared.units_report.weight_approximations == (entry,)
    assert not control.units_report.weight_approximations
    assert measured.best._prepared.units_report.weight_approximations == (entry,)
    for name in ("target_met", "input_bound", "split_bound", "achieved_precision"):
        assert getattr(result.units_report, name) == getattr(control.units_report, name)
    # The table report carries the apportioned weights; the error belongs to the unit report.
    (destination,) = native_report(placed, "ebb")["controller"]
    (router,) = destination["programmed"]
    assert [member["weight"] for member in router["members"]] == [L - 2, 1]
    assert "max_relative_error" not in repr(destination)
    assert placed.delivered.tolist() == [[6400]]


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (controller, "destination_table"),
        (controller, "table_report"),
        (controller.ControllerSetup, "leaf_config"),
    ],
)
def test_a_failure_while_a_table_is_built_publishes_nothing_and_a_retry_succeeds(
    owner, name, monkeypatch
):
    value = controller_fixture(1)
    before = (
        value.controller.forwarding_groups,
        value.demands,
        value.controller.igp_domain,
        value.controller.bgp_edge,
    )
    original = getattr(owner, name)
    calls = []

    def failing(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise MemoryError("planted")
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, failing)
    with pytest.raises(MemoryError, match="planted"):
        value.prepare()
    assert (
        value.controller.forwarding_groups,
        value.demands,
        value.controller.igp_domain,
        value.controller.bgp_edge,
    ) == before
    retried = value.prepare()
    clean = controller_fixture(1).prepare()
    assert (
        retried.rosters["ebb"].controller_tables
        == clean.rosters["ebb"].controller_tables
    )
    assert table(retried, "DC_B", "ebb").weights == table(clean, "DC_B", "ebb").weights


def test_workers_change_nothing():
    prep = fixture("next_hop")
    rows = [
        int(PlacementQuery("d").run(prep, workers=workers).delivered[0, 0])
        for workers in (1, 4)
    ]
    assert rows == [9600, 9600]


def test_the_fixture_at_its_lossless_bound_in_every_scope():
    assert delivered(fixture("all_routers"))[0] == {"dc|0": 9600}
    plain = plain_network(
        FIXTURE_LINKS,
        (
            demand(
                "^DC_A$",
                "^DC_B$",
                150,
                t3api.ForwardingModel(t3api.ShortestPaths()),
                id="dc",
            ),
        ),
        1 / 64,
    )
    # Native ECMP without a controller: H gives the odd unit to DC_A->A1, as group 1:1 does.
    assert delivered(plain)[0] == {"dc|0": 6401}
