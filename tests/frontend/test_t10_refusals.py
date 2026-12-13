"""Declared authored refusals and bandwidth checks before endpoint binding."""

import subprocess
import sys
from unittest.mock import patch

import netlab_model as nm
import pytest

import ngraph as ng
from ngraph import frontend
from ngraph.analysis import controller, programs
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.frontend.test_t10_review import _model
from tests.prepared import prepare as ng_prepare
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
    # Use placement so the unchanged answers format can publish valid questions.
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


@pytest.mark.parametrize(
    "entry",
    [
        "prepare-demand",
        "prepare-capacity",
        "capacity",
    ],
)
@pytest.mark.parametrize(
    ("destination", "minimum"), [(2, 2**62), (1, 2**62), (2, 0), (1, 0)]
)
def test_bandwidth_is_checked_before_endpoint_binding(entry, destination, minimum):
    net = Network(("A", "B"), (0,), (1,), (2,), (1,))
    units = UnitsSettings(1)
    prepared = ng_prepare(net, units=units)
    mesh = ng.Mesh("m", 1, ng.DistributedTE(min_unreserved_bandwidth=minimum))
    flow = ng.Flow((0,), (destination,))
    declaration = Demand("d", 1, flow, mesh)
    if entry == "prepare-demand":

        def run():
            return ng_prepare(net, units=units, demands={"r": (declaration,)})

        path = ("demands", "r", 0)
    else:
        query = CapacityQuery((flow,), mesh, design_demand=1)
        if entry.startswith("prepare"):

            def run():
                return ng_prepare(net, units=units, queries=(query,))

            path = ("queries", 0)
        else:

            def run():
                return query.run(prepared)

            path = ("query",)
    if minimum:
        with pytest.raises(ng.UnitRangeError) as caught:
            run()
        assert caught.value.path == (
            *path,
            "forwarding",
            "routing",
            "min_unreserved_bandwidth",
        )
        assert caught.value.units == minimum
    elif destination == 2:
        with pytest.raises(ng.InputError) as caught:
            run()
        base = ("flows",) if entry in ("prepare-demand", "bind") else ("pairs", 0)
        assert caught.value.path == (*path, *base, "destinations", 0)
    else:
        assert run() is not None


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
