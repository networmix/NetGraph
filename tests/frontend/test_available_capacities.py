"""The capacity left in a case is the one that `max_utilization` is judged by."""

import math
from fractions import Fraction

import pytest
from netlab_model import CaseRows, TimeCaseResolver, ask, build_model, resolved_network

from ngraph import InputError, frontend

_HALF = Fraction(1, 2)


def _model(**changes):
    document = {
        "units": {"resolution": 1, "rate": "Gb/s"},
        "physical": {
            "A": {},
            "B": {},
            "d1": {"ends": ["A", "B"], "length": 10},
            "d2": {"ends": ["A", "B"], "length": 10},
        },
        "network": {
            "nodes": {"a": {"location": "A"}, "b": {"location": "B"}, "c": {}},
            "links": {
                "even": {"ends": ["a", "b"], "capacity": 41, "via": {"d1": 1, "d2": 1}},
                "sides": {
                    "ends": ["a", "b"],
                    "capacity": {"a": 41, "b": 21.5},
                    "via": {"d1": 1, "d2": 1},
                },
                "pair": {
                    "ends": ["a", "b"],
                    "count": 2,
                    "capacity": 10,
                    "via": "d1",
                },
                "other": {"ends": ["b", "c"], "capacity": 7.9},
            },
        },
        "domains": {
            "net": {
                "nodes": "**",
                "forwarding": {"routing": "centralized_te", "admission": "controlled"},
            }
        },
        "demands": {"d": {"source": "a", "destination": "b", "rate": 30}},
        "failures": {
            "cut": {"physical": ["d1", "d2"], "any": 1},
            "node": {"nodes": "c"},
            "gray": {"links": "even", "effect": "drop"},
        },
        "questions": {
            name: {
                "type": "placement",
                "demands": "d",
                "failures": name,
                "max_utilization": 0,
            }
            for name in ("cut", "node", "gray")
        },
    }
    document.update(changes)
    return build_model(document)


def _by_name(model, case, q=1, capacities=()):
    rows = resolved_network(model).link_rows
    left = frontend.available_capacities(model, case, q, capacities)
    return {
        model.links.addresses[int(row)]: pair
        for row, pair in zip(rows, left, strict=True)
    }


def _cases(model, question):
    request = ask(model, question)
    (study,) = request.studies
    return [
        CaseRows(
            nodes=tuple(map(int, study.cases.nodes.targets_at(i))),
            links=tuple(map(int, study.cases.links.targets_at(i))),
            circuits=study.cases.circuits[i],
            drop_nodes=tuple(map(int, study.cases.drop_nodes.targets_at(i))),
            drop_links=tuple(map(int, study.cases.drop_links.targets_at(i))),
        )
        for i in range(len(study.cases.causes))
    ]


def test_a_cut_leaves_the_live_circuits_rounded_down():
    model = _model()
    # The cut of d2 comes first; only d1 carries the pair.
    healthy, second, first = _cases(model, "cut")
    assert _by_name(model, healthy) == {
        "even": (41, 41),
        "sides": (41, 21),
        "pair[1]": (10, 10),
        "pair[2]": (10, 10),
        "other": (7, 7),
    }
    # One circuit of two: 41 / 2 and 21.5 / 2 round down to 20 and 10.
    left = {"even": (20, 20), "sides": (20, 10), "other": (7, 7)}
    assert _by_name(model, first) == {**left, "pair[1]": (0, 0), "pair[2]": (0, 0)}
    assert _by_name(model, second) == {
        **left,
        "pair[1]": (10, 10),
        "pair[2]": (10, 10),
    }
    assert _by_name(model, second, _HALF) == {
        "even": (Fraction(41, 2), Fraction(41, 2)),
        "sides": (Fraction(41, 2), Fraction(21, 2)),
        "pair[1]": (10, 10),
        "pair[2]": (10, 10),
        "other": (Fraction(15, 2), Fraction(15, 2)),
    }


def test_what_a_case_takes_away_has_no_capacity():
    model = _model()
    _, node = _cases(model, "node")
    assert _by_name(model, node)["other"] == (0, 0)
    _, gray = _cases(model, "gray")
    assert _by_name(model, gray)["even"] == (0, 0)
    network = resolved_network(model)
    wire, sender = int(network.link_rows[0]), int(network.b[0])
    for case in (
        CaseRows(edges=((wire, sender),)),
        CaseRows(drop_edges=((wire, sender),)),
    ):
        assert frontend.available_capacities(model, case, 1)[0] == (41, 0)


@pytest.mark.parametrize("question", ["cut", "node", "gray"])
@pytest.mark.parametrize("resolution", [1, 0.25])
def test_the_bound_is_judged_by_the_same_capacity(question, resolution):
    model = _model(units={"resolution": resolution, "rate": "Gb/s"})
    request = ask(model, question)
    result = frontend.run(request)
    network = request.network
    rows = {int(row): i for i, row in enumerate(network.link_rows)}
    (study,) = result.studies
    for case, fullest in zip(_cases(model, question), study.fullest, strict=True):
        wire, sender = fullest.edge
        side = int(sender != network.a[rows[wire]])
        left = frontend.available_capacities(model, case, result.q)[rows[wire]][side]
        assert left == fullest.capacity * result.q
        assert fullest.load > 0 or question == "gray"


def test_a_capacity_below_one_unit_is_refused():
    model = _model(units={"resolution": 32, "rate": "Gb/s"})
    with pytest.raises(InputError):
        frontend.available_capacities(model, CaseRows(), 32)


def _row(model, name):
    return int(model.links.rows(name)[0])


def test_a_new_capacity_takes_the_place_of_the_written_one():
    model = _model()
    even, sides = _row(model, "even"), _row(model, "sides")
    healthy, _, first = _cases(model, "cut")
    now = ((even, 100), (sides, Fraction(25, 2)))
    pairs = {"pair[1]": (10, 10), "pair[2]": (10, 10), "other": (7, 7)}
    assert _by_name(model, healthy, capacities=now) == {
        "even": (100, 100),
        "sides": (12, 12),
        **pairs,
    }
    # One circuit of two: 100 / 2, and 12.5 / 2 = 6.25 rounds down.
    assert _by_name(model, first, capacities=iter(now)) == {
        "even": (50, 50),
        "sides": (6, 6),
        **pairs,
        "pair[1]": (0, 0),
        "pair[2]": (0, 0),
    }
    down = CaseRows(links=(even,))
    assert _by_name(model, down, capacities=now)["even"] == (0, 0)


def test_the_unit_is_checked_against_the_new_capacity():
    model = _model(units={"resolution": 32, "rate": "Gb/s"})
    rows = [int(row) for row in resolved_network(model).link_rows]
    case = CaseRows()
    left = frontend.available_capacities(model, case, 32, [(row, 70) for row in rows])
    assert left == ((64, 64),) * len(rows)
    with pytest.raises(InputError, match="16"):
        frontend.available_capacities(model, case, 32, [(row, 16) for row in rows])


@pytest.mark.parametrize(
    ("pairs", "place", "message"),
    [
        ([(999, 10)], (0, 0), "999"),
        ([(False, 10)], (0, 0), "expected an integer.*False"),
        ([(0, 10), (True, 10)], (1, 0), "expected an integer.*True"),
        ([(1 + 0j, 10)], (0, 0), "expected an integer"),
        ([(0, 10), (1, -1)], (1, 1), "-1"),
        ([(0, math.nan)], (0, 1), "nan"),
        ([(0, math.inf)], (0, 1), "inf"),
        ([(0, "10")], (0, 1), "real number"),
        ([(0, 20), (0, 24)], (1,), "one capacity for each link"),
        ([(0, 20), (0, 20)], (1,), "one capacity for each link"),
    ],
)
def test_new_capacities_are_checked_where_they_are_given(pairs, place, message):
    with pytest.raises(InputError, match=message) as refused:
        frontend.available_capacities(_model(), CaseRows(), 1, pairs)
    assert refused.value.path == ("capacities", *place)


def test_a_new_capacity_of_zero_closes_the_link():
    model = _model()
    even = _row(model, "even")
    assert _by_name(model, CaseRows(), capacities=[(even, 0)])["even"] == (0, 0)


def test_the_bound_of_a_gate_reads_the_capacity_that_a_campaign_installed():
    model = _model(
        rules=[{"nodes": "**", "set": {"detection_time": 0, "fib_update_time": 0}}],
        campaigns={
            "ports": {
                "select": {"links": "even"},
                "set": {"capacity": 100},
                "start": 0,
                "stages": [{"first": "100%", "order": ["name"]}],
                "via": ["swap"],
            }
        },
        maintenance={"swap": {"duration": 1, "phases": []}},
        questions={
            "gate": {"type": "placement", "demands": "d", "max_utilization": 1},
            "time": {
                "type": "loss_over_time",
                "demands": "d",
                "horizon": 10,
                "campaigns": ["ports"],
                "outages": [{"failures": "one", "start": 0}],
            },
        },
        failures={"one": {"physical": "d2"}},
        domains={
            "net": {
                "nodes": "**",
                "spf_delay": 0,
                "forwarding": {"routing": "shortest_paths", "admission": "none"},
            }
        },
    )
    time = ask(model, "time").time
    even = _row(model, "even")
    state = TimeCaseResolver(model).resolve(time.outages, capacities=[(even, 100)])
    assert state.capacities == ((even, 100),)
    request = ask(model, "gate", base=state)
    result = frontend.run(request)
    (fullest,) = result.studies[0].fullest
    index = list(request.network.link_rows).index(fullest.edge[0])
    left = frontend.available_capacities(
        model, state.failures, result.q, state.capacities
    )
    assert left[index][0] == fullest.capacity * result.q
    assert left[list(request.network.link_rows).index(even)] == (50, 50)
