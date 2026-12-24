"""Drawn demand from the question to its answer."""

import copy
from math import ceil

import netlab_model as nm
import pytest

from ngraph.frontend import run

SPREAD = {"mean": 1, "distribution": "lognormal", "sigma": 0.3}
DOCUMENT = {
    "units": {"rate": "Gb/s", "time": "ms", "resolution": 1},
    "network": {
        "nodes": {"a": {}, "b": {}, "c": {}},
        "links": {
            "ab": {"ends": ["a", "b"], "capacity": 100},
            "ac": {"ends": ["a", "c"], "capacity": 100},
            "cb": {"ends": ["c", "b"], "capacity": 100},
        },
    },
    "domains": {
        "wan": {
            "nodes": "**",
            "forwarding": {"routing": "centralized_te", "traffic_matrix": "forecast"},
        }
    },
    "demands": {
        "d": {
            "source": "a",
            "destination": "b",
            "rate": 80,
            "scale": SPREAD,
            "priority": 0,
        }
    },
    "failures": {"cut": {"links": "ab", "effect": "down"}},
    "questions": {
        "q": {"type": "placement", "demands": "**", "iterations": 12, "seed": 11}
    },
}


def document(forwarding=None, **question):
    doc = copy.deepcopy(DOCUMENT)
    doc["domains"]["wan"]["forwarding"].update(forwarding or {})
    doc["questions"]["q"].update(question)
    return doc


def answer(doc, **options):
    model = nm.build_model(doc)
    request = nm.ask(model, "q")
    return request, nm.attach(model, request, run(request, evidence=True, **options))


def offers(request):
    """Each draw of the only demand, rounded up to whole units."""
    cases = range(len(request.studies[0].demand_factors))
    return [ceil(request.case_amounts(0, case)[0]) for case in cases]


@pytest.mark.parametrize("admission", ["controlled", "none"])
def test_every_draw_is_offered_to_the_paths_of_the_forecast(admission):
    request, result = answer(document({"admission": admission}), workers=2)
    study = result.studies[0]
    amounts = offers(request)
    assert amounts[0] == 80 and max(amounts) > 100
    for case, offered in enumerate(amounts):
        delivered = min(offered, 100)
        assert list(study.value("offered", case)) == [offered]
        assert list(study.value("delivered", case)) == [delivered]
        assert list(study.value("lost_capacity", case)) == [offered - delivered]
        assert list(study.value("lost_path", case)) == [0]


def test_headroom_and_a_measured_matrix_use_the_detour():
    for forwarding in ({"headroom": 1.8}, {"traffic_matrix": "measured"}):
        request, result = answer(document(forwarding, max_loss_ratio=0))
        assert max(offers(request)) > 100
        assert result.verdict == "held"


@pytest.mark.parametrize("effect", ["down", "drop"])
def test_a_failure_and_a_draw_are_one_case(effect):
    doc = document(failures="cut")
    doc["failures"]["cut"]["effect"] = effect
    request, result = answer(doc)
    study = result.studies[0]
    for case, offered in enumerate(offers(request)[1:], 1):
        lost = {
            name: study.value(name, case)[0] for name in ("lost_capacity", "lost_path")
        }
        # The controller lays the forecast around a link that it sees fail.
        carried = min(offered, 100) if effect == "down" else 0
        assert list(study.value("offered", case)) == [offered]
        assert list(study.value("delivered", case)) == [carried]
        assert sum(lost.values()) == offered - carried


def test_one_case_is_measured_in_the_units_of_the_whole_question():
    doc = document(iterations=40)
    del doc["units"]["resolution"]
    doc["demands"]["d"]["scale"] = {**SPREAD, "sigma": 4}
    request, result = answer(doc)
    study = result.studies[0]
    for case in range(1, 41):
        one = request.for_case(0, case)
        again = nm.attach(request.model, one, run(one))
        assert again.q == result.q
        for name in ("offered", "delivered", "lost_capacity"):
            assert list(again.studies[0].value(name, 1)) == list(
                study.value(name, case)
            )


def test_a_demand_without_a_tunnel_lost_it_to_capacity():
    for admission in ("controlled", "none"):
        doc = document({"admission": admission})
        doc["network"]["nodes"]["far"] = {}
        doc["demands"]["d"]["rate"] = 200
        doc["demands"]["late"] = {
            "source": "a",
            "destination": "b",
            "rate": 10,
            "priority": 1,
        }
        doc["demands"]["cut_off"] = {
            "source": "a",
            "destination": "far",
            "rate": 5,
            "priority": 2,
        }
        request, result = answer(doc)
        names = request.model.demands.address(request.demands.rows)
        late, cut_off = names.index("late"), names.index("cut_off")
        study = result.studies[0]
        for case in range(len(offers(request))):
            assert study.value("lost_capacity", case)[late] == 10
            assert study.value("lost_path", case)[late] == 0
            assert study.value("lost_path", case)[cut_off] == 5
            assert study.value("lost_capacity", case)[cut_off] == 0


def test_a_scale_search_does_not_use_the_forecast():
    doc = document({"headroom": 1.8})
    doc["questions"]["q"] = {
        "type": "max_scale",
        "demands": "**",
        "resolution": 0.01,
    }
    model = nm.build_model(doc)
    request = nm.ask(model, "q")
    result = nm.attach(model, request, run(request))
    # Both ways carry 200, which is 2.5 times 80.
    assert result.scalar == 2.5


def test_the_answer_document_reads_back():
    doc = document(max_loss_ratio=[{"demands": "d", "limit": 0.01}])
    request, result = answer(doc)
    lost = [max(0, offered - 100) / offered for offered in offers(request)]
    broken = [case for case, ratio in enumerate(lost) if ratio > 0.01]
    assert [violation.case for violation in result.violating] == broken != []
    written = nm.project_answers(
        request.model,
        [result],
        versions=dict.fromkeys(("netgraph-core", "ngraph"), "0"),
    )
    (row,) = nm.build_answers(written)["answers"]
    assert row["verdict"] == "violated"
