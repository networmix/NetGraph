"""Declared authored refusals and bandwidth checks before endpoint binding."""

import subprocess
import sys
from unittest.mock import patch

import netlab_model as nm
import pytest

import ngraph as ng
from ngraph import frontend
from ngraph.analysis import controller, programs
from tests.frontend.test_published_readings import _model
from tests.prepared import prepare_request


def _pinned_route(nodes):
    doc = _model({"ad": 17, "ac": 11, "bd": 12})
    doc["domains"]["net"]["forwarding"] = {
        "routing": "pinned",
        "routes": {"r": {"nodes": list(nodes)}},
    }
    return doc


@pytest.mark.parametrize(
    ("nodes", "part", "reason"),
    [
        ("AC", 1, "not at a destination"),
        ("BD", 0, "not a source"),
    ],
)
def test_bad_route_ends_refuse_at_the_authored_node(nodes, part, reason):
    request = nm.ask(nm.build_model(_pinned_route(nodes)), "most")
    for entry in prepare_request, frontend.run:
        with pytest.raises(nm.Refused) as refused:
            entry(request)
        (issue,) = refused.value.refusals
        assert issue.rule == "engine-refused" and reason in issue.message
        assert issue.places[0].key_path == (
            "domains",
            "net",
            "forwarding",
            "routes",
            "r",
            "nodes",
            nm.Index(part),
        )
        cause = refused.value.__cause__
        assert isinstance(cause, ng.InputError)
        assert reason in cause.reason


@pytest.mark.parametrize("kind", [TypeError, ValueError])
def test_programming_errors_in_route_definition_propagate(kind):
    request = nm.ask(nm.build_model(_pinned_route("AD")), "most")
    assert frontend.run(request).native[0].scale is not None
    for entry in prepare_request, frontend.run:
        error = kind("planted programming error constructing a named route")
        with patch.object(programs, "route_definition", side_effect=error):
            with pytest.raises(kind) as caught:
                entry(request)
            assert caught.value is error


def test_programming_error_in_wcmp_population_propagates():
    doc = _model({"ab": 10, "ac": 10, "bd": 10, "cd": 10}, rate=4)
    doc["domains"]["net"]["forwarding"] = {
        "routing": "wcmp_controller",
        "scope": "group",
        "igp_domain": {"nodes": ["B", "C"]},
        "bgp_edge": {"nodes": ["A", "D"]},
        "forwarding_groups": {
            "branch": {"router": "A", "groups": [{"link": "ab"}, {"link": "ac"}]}
        },
    }
    doc["questions"] = {"fit": {"type": "placement", "demands": "d"}}
    request = nm.ask(nm.build_model(doc), "fit")
    result = frontend.run(request)
    assert int(result.studies[0].delivered[0, 0]) * result.q == 4
    for entry in prepare_request, frontend.run:
        error = TypeError("planted programming error resolving the IGP population")
        with patch.object(controller, "_population", side_effect=error):
            with pytest.raises(TypeError) as caught:
                entry(request)
            assert caught.value is error


def test_cli_declared_invalid_route_has_no_traceback(tmp_path):
    import yaml

    doc = _pinned_route("AC")
    # Check that a placement refusal leaves the existing answers file intact.
    doc["questions"]["most"]["type"] = "placement"
    doc["questions"]["most"].pop("resolution")
    model = tmp_path / "input.yaml"
    model.write_text(yaml.safe_dump(doc), encoding="utf-8")
    target = tmp_path / "answers.json"
    target.write_bytes(b"old")
    process = subprocess.run(
        [sys.executable, "-B", "-m", "ngraph", "run", str(model), "-r", str(target)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert process.returncode == 1 and not process.stdout
    assert "not at a destination" in process.stderr
    assert "input.yaml:" in process.stderr and "Traceback" not in process.stderr
    assert target.read_bytes() == b"old"


@pytest.mark.parametrize("kind", ["placement", "max_scale"])
@pytest.mark.parametrize(
    ("policy", "field", "suggestion", "repair"),
    [
        (
            {"routing": "centralized_te", "admission": "none"},
            "admission",
            "admission: controlled",
            {"admission": "controlled"},
        ),
        (
            {
                "routing": "shortest_paths",
                "allocation": "optimized",
                "admission": "none",
            },
            "admission",
            "admission: controlled",
            {"admission": "controlled"},
        ),
        (
            {"routing": "shortest_paths", "tie_break": "higher_capacity"},
            "tie_break",
            "multipath: false or parallel_edges: false",
            {"parallel_edges": False},
        ),
        (
            {
                "routing": "shortest_paths",
                "tie_break": "higher_capacity",
                "multipath": False,
            },
            "tie_break",
            "tie_break: fewer_hops",
            {"tie_break": "fewer_hops"},
        ),
    ],
)
def test_forwarding_refusals_suggest_model_values(
    kind, policy, field, suggestion, repair
):
    doc = _model({"ad": 10, "bd": 10})
    doc["domains"]["net"]["forwarding"] = policy
    if policy.get("multipath") is False:
        doc["demands"]["d"].update(source=["A", "B"], mode="combine")
    question = {"type": kind, "demands": "d"}
    if kind == "max_scale":
        question["resolution"] = 1
    doc["questions"] = {"q": question}
    request = nm.ask(nm.build_model(doc), "q")
    with pytest.raises(nm.Refused) as refused:
        frontend.run(request, workers=1)
    (issue,) = refused.value.refusals
    assert issue.rule == "engine-refused"
    assert issue.places[0].key_path == ("domains", "net", "forwarding", field)
    assert suggestion in issue.message
    doc["domains"]["net"]["forwarding"] = policy | repair
    frontend.run(nm.ask(nm.build_model(doc), "q"), workers=1)


def test_untyped_native_validation_error_is_not_classified_by_its_message(monkeypatch):
    from ngraph.analysis import validation

    request = nm.ask(nm.build_model(_model({"ad": 17})), "most")
    error = ValueError("ShortestPaths OPTIMIZED requires admission=LOSSLESS")

    def unexpected(*args, **kwargs):
        raise error

    monkeypatch.setattr(validation.ngc, "evaluate_pairs", unexpected)
    with pytest.raises(ValueError) as caught:
        prepare_request(request)
    assert caught.value is error


def test_untyped_error_from_unit_conversion_is_not_a_range_refusal(monkeypatch):
    from ngraph.analysis import units

    request = nm.ask(nm.build_model(_model({"ad": 17})), "most")
    error = ValueError("planted internal unit conversion defect")

    def unexpected(*args, **kwargs):
        raise error

    monkeypatch.setattr(units, "_capacity_units", unexpected)
    with pytest.raises(ValueError) as caught:
        prepare_request(request)
    assert caught.value is error
