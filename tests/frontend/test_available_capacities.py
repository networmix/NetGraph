"""The capacity left in a case is the one that `max_utilization` is judged by."""

from fractions import Fraction

import pytest
from netlab_model import CaseRows, ask, build_model, resolved_network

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


def _by_name(model, case, q=1):
    rows = resolved_network(model).link_rows
    left = frontend.available_capacities(model, case, q)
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
