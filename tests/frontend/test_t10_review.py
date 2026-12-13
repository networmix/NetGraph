"""Regression witnesses for the model frontend and its answers document."""

import json
import os
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import netlab_model as nm
import pytest
import yaml

import ngraph as ng
from ngraph import frontend
from ngraph.analysis import demands, preparation, topology
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.cli import main
from ngraph.frontend import _bridge
from ngraph.model._typed_network import Network
from tests.frontend.test_signed_frontend import _maintenance_bounds
from tests.prepared import prepare as ng_prepare
from tests.prepared import prepare_request, run_scale


def _model(links, rate=10):
    return {
        "units": {"resolution": 1 / 4096},
        "network": {
            "nodes": {n: {} for n in "ABCD"},
            "links": {
                name: {"ends": list(name.upper()), "capacity": value}
                for name, value in links.items()
            },
        },
        "domains": {
            "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
        },
        "demands": {"d": {"source": "A", "destination": "D", "rate": rate}},
        "questions": {
            "most": {"type": "max_scale", "resolution": 0.01, "demands": "d"}
        },
    }


def _capacity_text(name="flow"):
    return f"""
units: {{resolution: {1 / 4096}}}
network:
  nodes: {{A: {{}}, B: {{}}}}
  links: {{ab: {{ends: [A, B], capacity: 17}}}}
questions:
  {name}: {{type: max_flow, source: A, destination: B}}
"""


@pytest.mark.parametrize("kind", ["placement", "max_flow"])
def test_native_is_healthy_when_the_selected_studies_have_only_drains(kind):
    doc = _maintenance_bounds()
    args = (
        {"demands": "ac"}
        if kind == "placement"
        else {"source": "A", "destination": "C"}
    )
    doc["questions"] = {
        "each": {"type": kind, "maintenance": {"swap": {"any": 1}}, **args}
    }
    model = nm.build_model(doc)
    request = nm.ask(model, "each")
    result = frontend.run(request, workers=1)
    assert result.native.cases == (ng.Case(),)
    assert int(result.native.delivered[0, 0]) * result.q == 8
    field = "delivered" if kind == "placement" else "flow"
    assert [
        int(getattr(study, field)[0, 0]) * result.q for study in result.studies
    ] == [4, 6]


def test_replay_keeps_ranked_and_dense_loads_with_or_without_the_flag(tmp_path, capsys):
    fixtures = yaml.safe_load(
        Path(__file__).with_name("fixtures").joinpath("cases-tables.yaml").read_text()
    )
    (source,) = next(
        case for case in fixtures["cases"] if case["id"].startswith("E09-")
    )["docs"]
    path = tmp_path / "model.yaml"
    doc = yaml.safe_load(source)
    network_only = {
        key: value for key, value in doc.items() if key not in {"results", "questions"}
    }
    doc["results"]["one"]["model"]["digest"] = nm.view_digest(
        nm.build_model(network_only)
    )
    path.write_text(yaml.safe_dump(doc))
    model = nm.read_model(path)
    request = nm.ask(model, "q")
    for keep in (False, True):
        switches = ["--loads"] if keep else []
        args = ["run", str(path), "--question", "q", *switches]
        output = tmp_path / "answers.json"
        main([*args, "-r", str(output)])
        main([*args, "-r", "-"])
        assert capsys.readouterr().out.encode("utf-8") == output.read_bytes()
        (answer,) = nm.read_answers(output)["answers"]
        state = answer["result"]["studies"][0]["cases"][0]
        assert state["most_loaded_wires"][0]["load_units"] == 3276
        assert state["edge_flows"] == {"st": {"s": 3276, "t": 0}}
        result = frontend.run(request, outputs=ng.Outputs(loads=keep))
        (reading,) = nm.attach(model, request, result).studies
        [(wire, sender, load, capacity)] = reading.loaded(0)
        assert model.links.addresses[wire] == "st"
        assert model.nodes.addresses[sender] == "s"
        assert (load, capacity) == (Fraction(3276, 32768), Fraction(1, 10))


@pytest.mark.parametrize(
    ("flag", "wire", "expected"),
    [
        (
            "by_tunnel",
            "by_tunnel",
            [
                {
                    "entry_id": 0,
                    "head": {"node": "A"},
                    "status": "up",
                    "assigned_units": 69632,
                    "delivered_units": 69632,
                    "total_edge_drop_units": 0,
                }
            ],
        ),
        ("plan", "plan", {"unavailable": "inapplicable"}),
        ("drops_by_edge", "edge_drops", []),
    ],
)
def test_individual_capacity_readings_are_published(
    tmp_path, capsys, flag, wire, expected
):
    path = tmp_path / "model.yaml"
    path.write_text(_capacity_text())
    main(["run", str(path), "-r", "-", "--" + flag.replace("_", "-")])
    (answer,) = nm.build_answers(json.loads(capsys.readouterr().out))["answers"]
    (pair,) = answer["result"]["studies"][0]["cases"][0]["pairs"]
    assert pair["result"][wire] == expected
    assert "call_delivered_units" not in pair["result"]
    model = nm.read_model(path)
    req = nm.ask(model, "flow")
    result = frontend.run(req, outputs=ng.Outputs(**{flag: True}))
    (row,) = nm.attach(model, req, result).studies[0].output(flag, 0)
    if flag == "by_tunnel":
        assert row.value[0].delivered == expected[0]["delivered_units"]
    elif flag == "plan":
        assert row.value.reason == expected["unavailable"]
    else:
        assert row.value == ()


@pytest.mark.parametrize(
    "site",
    [
        (_bridge, "_bind_columns"),
        (_bridge, "_ShortestPaths"),
        (demands, "materialize_config"),
        (demands, "validate_model"),
    ],
    ids=["binder", "constructor", "materializer", "validator"],
)
def test_faults_keep_their_type_or_their_structured_refusal(site, monkeypatch):
    request = nm.ask(nm.build_model(_model({"ad": 17})), "most")
    bug = TypeError("internal implementation bug")

    def raw(*args, **kwargs):
        raise bug

    with monkeypatch.context() as patch:
        patch.setattr(*site, raw)
        with pytest.raises(TypeError) as caught:
            prepare_request(request)
        assert caught.value is bug
    cause = ng.InputTypeError(("routing", "allocation"), "declared test refusal", 4)

    def structured(*args, **kwargs):
        raise cause

    monkeypatch.setattr(*site, structured)
    with pytest.raises(nm.Refused) as refused:
        prepare_request(request)
    (issue,) = refused.value.refusals
    assert issue.rule == "engine-refused" and cause.reason in issue.message
    original = refused.value.__cause__
    assert isinstance(original, ng.InputTypeError)
    assert original.path[-2:] == cause.path and original.reason == cause.reason
    assert original.value == cause.value
    if original is not cause:
        assert original.__cause__ is cause


def test_roster_rate_refusal_points_at_the_correct_authored_row():
    doc = _model({"ad": 17})
    doc["units"] = {"resolution": 1}
    doc["demands"]["z"] = {"source": "A", "destination": "D", "rate": 2**62}
    doc["questions"]["most"]["demands"] = "**"
    request = nm.ask(nm.build_model(doc), "most")
    for entry in prepare_request, frontend.run:
        with pytest.raises(nm.Refused) as refused:
            entry(request)
        (issue,) = refused.value.refusals
        assert issue.places[0].key_path == ("demands", "z", "rate")
        cause = refused.value.__cause__
        assert isinstance(cause, ng.UnitRangeError)
        assert cause.path == ("demands", "most", 1, "rate") and cause.units == 2**62


def test_amount_range_precedes_endpoint_binding_for_planning_and_running():
    net = Network(("A", "B"), (0,), (1,), (2,), (1,))
    units = UnitsSettings(1)
    prepared = ng_prepare(net, units=units)
    query = CapacityQuery(
        (ng.Flow((0,), (2,)),), ng.ForwardingModel(ng.ShortestPaths()), offer=2**62
    )
    with pytest.raises(ng.UnitRangeError) as running:
        query.run(prepared)
    assert running.value.path == ("query", "offer")
    with pytest.raises(ng.UnitRangeError) as planning:
        ng_prepare(net, units=units, queries=(query,))
    assert planning.value.path == ("queries", 0, "offer")


def _pooled_model():
    doc = _model({"ac": 100, "bc": 100, "cd": 17})
    doc["demands"]["d"].update(source=["A", "B"], mode="combine")
    doc["domains"]["net"] = {
        "nodes": "**",
        "transit": True,
        "meshes": {
            "pool": {
                "demands": "d",
                "routing": "centralized_te",
                "source_allocation": "optimized",
                "count": 2,
                "admission": "none",
            }
        },
    }
    return nm.build_model(doc)


def test_pooled_search_reuses_one_graph_for_adjacent_grid_probes(monkeypatch):
    compile_columns = topology._compile_columns
    graphs = []

    def observe(*args, **kwargs):
        compiled = compile_columns(*args, **kwargs)
        if compiled._ingresses:
            graphs.append(compiled.graph.uid())
        return compiled

    monkeypatch.setattr(topology, "_compile_columns", observe)
    monkeypatch.setattr(preparation, "_compile_columns", observe)
    request = nm.ask(_pooled_model(), "most")
    (answer,) = frontend.run(request, workers=1).native
    assert answer.scale == Fraction(17, 10)
    assert [(p.scale, p.outcome) for p in answer.history] == [
        (Fraction(171, 100), "infeasible"),
        (Fraction(17, 10), "feasible"),
    ]
    assert len(graphs) == 1


def test_pooled_search_uses_the_probe_offer_after_a_capacity_reduction():
    request = nm.ask(_pooled_model(), "most")
    prepared = prepare_request(request)
    case = ng.Case(capacities={0: 1, 1: 1})
    (search,) = run_scale(
        MaxScaleQuery(request.question),
        prepared,
        cases=(case,),
        outputs=ng.Outputs(forwarding=True),
        resolution=Fraction(1, 10),
        up_to=Fraction(2, 5),
    )
    assert search.scale == Fraction(1, 5)
    (forwarding,) = search.best.outputs.forwarding
    graph = forwarding._topology
    assert {
        int(graph.graph.edge_capacity_units()[i]) * prepared.q
        for i in graph._private_edges
    } == {2}


def test_stdout_is_the_same_utf8_document_under_a_latin1_encoding(tmp_path):
    path = tmp_path / "model.yaml"
    path.write_text(_capacity_text("débit"), encoding="utf-8")
    target = tmp_path / "answers.json"
    args = [sys.executable, "-B", "-m", "ngraph", "run", str(path), "-r"]
    env = {**os.environ, "LC_ALL": "C", "PYTHONIOENCODING": "latin-1"}
    subprocess.run([*args, str(target)], env=env, check=True, timeout=15)
    stdout = subprocess.run(
        [*args, "-"], env=env, check=True, capture_output=True, timeout=15
    ).stdout
    assert stdout == target.read_bytes()
    assert json.loads(stdout.decode("utf-8"))["answers"][0]["question"] == "débit"


def test_real_native_configuration_refusal_points_at_its_authored_field():
    doc = _model({"ac": 100, "bc": 100, "cd": 17})
    doc["demands"]["d"].update(source=["A", "B"], mode="combine")
    doc["domains"]["net"]["forwarding"].update(
        multipath=False, tie_break="higher_capacity"
    )
    request = nm.ask(nm.build_model(doc), "most")
    for entry in prepare_request, frontend.run:
        with pytest.raises(nm.Refused) as refused:
            entry(request)
        (issue,) = refused.value.refusals
        assert issue.rule == "engine-refused"
        assert issue.places[0].key_path == ("domains", "net", "forwarding", "tie_break")
        fault = refused.value.__cause__
        assert fault.path == (
            "demands",
            "most",
            0,
            "forwarding",
            "routing",
            "tie_break",
        )
        assert "requires tie_break=FEWER_HOPS" in fault.reason


_AB = {"link": "ab", "from": "A"}


@pytest.mark.parametrize(
    ("flag", "slot", "expected"),
    [
        ("edge-flows", ("edge_flows",), {"links": {"ab": {"A": 69632, "B": 0}}}),
        ("residual", ("residual",), {"ab": {"A": 0, "B": 69632}}),
        (
            "edge-reservations",
            ("edge_reservations",),
            {"links": {"ab": {"A": 0, "B": 0}}},
        ),
        ("min-cut", ("min_cut",), [_AB]),
        ("saturated-boundary-edges", ("saturated_boundary_edges",), [_AB]),
        (
            "by-source",
            ("result", "by_source"),
            [
                {
                    "source": {"node": "A"},
                    "offered_units": None,
                    "admitted_units": 69632,
                    "delivered_units": 69632,
                    "source_drop_units": 0,
                    "total_edge_drop_units": 0,
                },
            ],
        ),
        ("calls", ("result", "call_delivered_units"), 69632),
        ("cost", ("result", "total_cost"), 69632),
        (
            "cost-distribution",
            ("cost_distribution",),
            {
                "kind": "marginal_curve",
                "cost_domain": "physical_network",
                "bins": [{"marginal_cost": 1, "units": 69632}],
            },
        ),
        ("loads", None, None),
        ("forwarding", None, None),
    ],
)
def test_other_capacity_flags_have_an_individual_reading_or_a_named_refusal(
    tmp_path, capsys, flag, slot, expected
):
    path = tmp_path / "model.yaml"
    path.write_text(_capacity_text())
    args = ["run", str(path), "-r", "-", "--" + flag]
    if slot is None:
        with pytest.raises(SystemExit) as error:
            main(args)
        streams = capsys.readouterr()
        assert error.value.code == 1 and not streams.out
        assert f"--{flag}" in streams.err
    else:
        main(args)
        (answer,) = nm.build_answers(json.loads(capsys.readouterr().out))["answers"]
        (reading,) = answer["result"]["studies"][0]["cases"][0]["pairs"]
        for field in slot:
            reading = reading[field]
        assert reading == expected
