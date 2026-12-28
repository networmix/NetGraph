"""Round-trip model questions and their evidence through the shared answers reader."""

import json
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import netlab_model as n
import pytest

from ngraph import (
    InputError,
    InputTypeError,
    Outputs,
    __version__,
    frontend,
)
from ngraph.cli import main
from tests.frontend.test_max_scale_attach import model_and_native
from tests.frontend.test_path_cost_distribution import crossed, recorded_and_ecmp
from tests.frontend.test_placement_requests import NOT_SETTLED, _crossing_tunnels
from tests.frontend.test_signed_frontend import _maintenance_bounds


def _write(tmp_path, model):
    path = tmp_path / "model.yaml"
    path.write_text(n.write_model(model) if isinstance(model, n.Model) else model)
    return path


def _publish(path, *args):
    output = path.with_suffix(".json")
    main(["run", str(path), "-r", str(output), "--workers", "1", "--quiet", *args])
    return output


def _answers(path, *args):
    return {
        answer["question"]: answer
        for answer in n.read_answers(_publish(path, *args))["answers"]
    }


def _case(answer, study=0, case=0):
    return n.unfold_case(answer, study, case)


@pytest.fixture
def scale_model(tmp_path):
    return _write(
        tmp_path,
        """\
units: {resolution: 1}
network:
  nodes: {A: {}, B: {}}
  links: {ab: {ends: [A, B], capacity: 10}}
domains:
  net: {nodes: "**", forwarding: {routing: shortest_paths}}
demands:
  d: {source: A, destination: B, rate: 2}
questions:
  flow: {type: max_flow, source: A, destination: B}
  scale: {type: max_scale, resolution: 0.01, demands: d}
  scaled: {type: placement, demands: d, scale: scale}
""",
    )


@pytest.mark.parametrize("limit", [2, 4])
def test_public_grid_answer_and_dependent_placement_project_with_evidence(
    scale_model, limit
):
    doc = n.read_document(scale_model.read_bytes(), name=str(scale_model)).data()
    doc["questions"]["scale"].update(resolution=0.25, up_to=limit)
    model = n.build_model(doc)
    request = n.ask(model, "scale")
    versions = {"ngraph": __version__, "netgraph-core": version("netgraph-core")}
    result = frontend.run(request, workers=1, evidence=True)
    prior = n.attach(model, request, result)
    assert prior.scalar == limit
    dependent = n.ask(model, "scaled", answers={"scale": prior})
    placement = n.attach(
        model, dependent, frontend.run(dependent, workers=1, evidence=True)
    )
    scale, placement = n.project_answers(model, [prior, placement], versions=versions)[
        "answers"
    ]
    assert scale["result"]["scale"] == placement["result"]["scale"] == limit
    assert "search" not in scale["result"]
    witness = _case(scale)
    assert witness["scale"] == limit
    assert witness["stop_reason"] == "up_to"
    assert witness["best_probe"] == 0
    assert [(probe["scale"], probe["outcome"]) for probe in witness["history"]] == [
        (limit, "feasible")
    ]
    for answer in (scale, placement):
        (row,) = _case(answer)["rows"]
        assert row["demand"] == "d"
        assert row["result"]["delivered_units"] == 2 * limit


def test_scale_grid_history_round_trips(tmp_path):
    path = _write(
        tmp_path,
        """\
units: {resolution: 1}
network:
  nodes: {A: {}, B: {}}
  links: {ab: {ends: [A, B], capacity: 18}}
domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}
demands: {d: {source: A, destination: B, rate: 12}}
questions:
  flow: {type: max_flow, source: A, destination: B}
  scale: {type: max_scale, resolution: 0.01, demands: d}
""",
    )
    output = _publish(path)
    flow, scale = n.read_answers(output)["answers"]
    assert "search" not in flow["result"]
    assert scale["result"]["scale"] == "3/2"
    case = _case(scale)
    assert case["scale"] == "3/2"
    assert case["totals"]["delivered_units"] == 18
    assert "search" not in scale["result"]
    assert case["stop_reason"] == "resolution"
    assert [(p["scale"], p["outcome"]) for p in case["history"]] == [
        ("151/100", "infeasible"),
        ("3/2", "feasible"),
    ]


def test_scale_requested_residual_is_independent_of_evidence(scale_model):
    doc = n.read_document(scale_model.read_bytes(), name=str(scale_model)).data()
    doc["questions"]["scale"]["up_to"] = 4
    model = n.build_model(doc)
    request = n.ask(model, "scale")
    readings = []
    for evidence in (False, True):
        result = frontend.run(
            request,
            workers=1,
            outputs=Outputs(residual=True),
            evidence=evidence,
        )
        answer = n.attach(model, request, result)
        assert answer.scalar == 4
        residual = answer.studies[0].output("residual", 0)
        assert isinstance(residual, tuple)
        (row,) = residual
        value = row.value
        assert isinstance(value, n.DenseReading)
        readings.append(
            (
                row.position,
                row.expansion,
                value.link_rows,
                value.values.tolist(),
                value.ingress,
            )
        )
    assert readings == [(0, 0, (0,), [[2], [10]], ())] * 2


def test_evidence_rejects_non_boolean(scale_model):
    request = n.ask(n.read_model(scale_model), "scale")
    with pytest.raises(InputTypeError) as caught:
        frontend.run(request, evidence=1)
    assert caught.value.path == ("evidence",)
    assert str(caught.value) == "evidence: expected bool, got 1"


@pytest.mark.parametrize(
    ("name", "flag", "reason", "printed"),
    [
        ("scale", "forwarding", "cannot publish as a document reading", None),
        (
            "flow",
            "loads",
            "a max_flow question has no such reading; use edge_flows",
            "a max_flow question has no --loads reading; use --edge-flows",
        ),
    ],
)
def test_evidence_path_keeps_publication_refusals(
    scale_model, capsys, name, flag, reason, printed
):
    request = n.ask(n.read_model(scale_model), name)
    outputs = Outputs(**{flag: True})
    if name == "flow":
        with pytest.raises(n.Refused) as native:
            frontend.run(request, outputs=outputs, evidence=False)
        assert native.value.refusals[0].message == (
            "a max_flow question has no loads reading; use edge_flows"
        )
    else:
        assert (
            frontend.run(request, outputs=outputs, evidence=False).token
            is request.token
        )
    assert frontend.run(
        request, outputs=Outputs(edge_flows=True), evidence=True
    ).token is (request.token)
    with pytest.raises(InputError) as caught:
        frontend.run(request, outputs=outputs, evidence=True)
    assert caught.value.path == ("outputs", flag)
    assert caught.value.value is True
    assert caught.value.reason == reason

    if printed is None:  # Only Python can read an installation.
        return
    with pytest.raises(SystemExit) as caught:
        main(["run", str(scale_model), "--question", name, f"--{flag}", "-r", "-"])
    assert caught.value.code == 1
    assert capsys.readouterr() == ("", f"Question {name!r}: {printed}\n")


@pytest.fixture
def mixed_delay_model(tmp_path):
    return _write(
        tmp_path,
        """\
units: {time: ms, resolution: 1}
network:
  nodes: {S: {}, A: {}, B: {}, T: {}}
  links:
    sa: {ends: [S, A], capacity: 10, delay: 1}
    at: {ends: [A, T], capacity: 10, delay: 1}
    sb: {ends: [S, B], capacity: 10, delay: 3}
    bt: {ends: [B, T], capacity: 4, delay: 4}
domains: {net: {nodes: '**', forwarding: {routing: shortest_paths}}}
demands:
  d: {source: S, destination: T, rate: 2}
questions:
  fit: {type: placement, demands: d, max_delay: 2}
  plain: {type: placement, demands: d}
  flow: {type: max_flow, source: S, destination: T}
  best: {type: max_scale, resolution: 0.01, demands: d}
  at-best: {type: placement, demands: d, scale: best, max_delay: 2}
""",
    )


@pytest.mark.parametrize(
    ("selected", "line"),
    [(("best",), 16), (("fit", "flow"), 15), (("at-best", "best"), 16)],
)
@pytest.mark.parametrize("save", [False, True])
def test_delay_distribution_refuses_an_explicit_nonplacement(
    mixed_delay_model, tmp_path, capsys, selected, line, save
):
    path = mixed_delay_model
    result = tmp_path / "answers.json"
    args = ["run", str(path), "--delay-distribution", "--workers", "1", "--quiet"]
    for name in selected:
        args.extend(("--question", name))
    with pytest.raises(SystemExit) as caught:
        main([*args, *(["-r", str(result)] if save else ["--no-results"])])
    assert caught.value.code == 1
    assert capsys.readouterr() == (
        "",
        f"delivered path delay requires a placement question, got True ({path}:{line}:9)\n",
    )
    assert not result.exists()


def _check_delay_bins(answer, fast, slow):
    assert _case(answer)["rows"][0]["delay_distribution"] == {
        "kind": "delivered_by_path_delay",
        "bins": [
            {"delay": 2, "delivered_units": fast},
            {"delay": 7, "delivered_units": slow},
        ],
    }


@pytest.mark.parametrize("question", ("fit", "/plain", "at-best"))
def test_delay_distribution_on_named_placement(mixed_delay_model, question):
    answers = _answers(
        mixed_delay_model, "--delay-distribution", "--question", question
    )
    if question == "at-best":
        assert tuple(answers) == ("best", "at-best")
        assert "delay_distribution" not in json.dumps(answers["best"])
        _check_delay_bins(answers["at-best"], 5, 4)
    else:
        name = question.lstrip("/")
        assert tuple(answers) == (name,)
        _check_delay_bins(answers[name], 1, 1)


def test_delay_distribution_on_all_placements_in_a_mixed_model(mixed_delay_model):
    answers = _answers(mixed_delay_model, "--delay-distribution")
    assert tuple(answers) == ("best", "at-best", "fit", "flow", "plain")
    assert "delay_distribution" not in json.dumps(answers["best"])
    assert "delay_distribution" not in json.dumps(answers["flow"])
    _check_delay_bins(answers["at-best"], 5, 4)
    _check_delay_bins(answers["fit"], 1, 1)
    _check_delay_bins(answers["plain"], 1, 1)


@pytest.mark.parametrize("has_flow", [False, True])
def test_delay_distribution_requires_a_placement_in_an_unnamed_run(
    mixed_delay_model, tmp_path, capsys, has_flow
):
    text = mixed_delay_model.read_text().split("questions:\n")[0]
    if has_flow:
        text += "questions:\n  flow: {type: max_flow, source: S, destination: T}\n"
    path = _write(tmp_path, text)
    result = tmp_path / "answers.json"
    with pytest.raises(SystemExit) as caught:
        main(["run", str(path), "--delay-distribution", "-r", str(result)])
    assert caught.value.code == 1
    assert capsys.readouterr() == (
        "",
        f"--delay-distribution requires at least one placement question ({path}/questions)\n",
    )
    assert not result.exists()


def test_delay_distribution_reports_time_question_before_checking_for_placements(
    mixed_delay_model, tmp_path, capsys
):
    text = mixed_delay_model.read_text().split("questions:\n")[0]
    path = _write(
        tmp_path,
        text + "questions:\n  timed: {type: loss_over_time, demands: d, horizon: 1}\n",
    )
    result = tmp_path / "answers.json"
    with pytest.raises(SystemExit) as caught:
        main(["run", str(path), "--delay-distribution", "-r", str(result)])
    assert caught.value.code == 1
    assert capsys.readouterr() == (
        "",
        "Question 'timed': NetGraph does not answer time questions.\n",
    )
    assert not result.exists()


def test_tutorial_round_trips_in_a_fresh_process(tmp_path):
    doc = (
        Path(__file__).parents[2] / "docs" / "getting-started" / "tutorial.md"
    ).read_text()
    path = _write(tmp_path, doc.split("```yaml\n", 1)[1].split("```", 1)[0])
    output = _publish(path)
    checked = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "import json, sys; from netlab_model import read_answers; "
            "print(json.dumps(read_answers(sys.argv[1])))",
            str(output),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    document = json.loads(checked.stdout)
    assert document["schema"] == "netlab-answers/10"
    assert document["provenance"]["versions"]["ngraph"] == __version__
    equal, free = document["answers"]
    assert equal["q"] == free["q"] == 1
    assert (equal["type"], free["type"]) == ("placement", "max_flow")
    # Without failures the healthy case has the whole weight and no cause.
    for answer in (equal, free):
        assert _case(answer)["cause_weights"] == [{"causes": [], "weight": "1/1"}]
    assert _case(equal)["rows"][0]["result"]["delivered_units"] == 4
    assert _case(free)["pairs"][0]["result"]["delivered_units"] == 12

    path.write_text(
        path.read_text().replace("    a-small: {ends: [A, B], capacity: 2}\n", "")
    )
    report = _answers(path, "--question", "unrestricted")["unrestricted"][
        "units_report"
    ]
    assert report["input_bound"]["label"] == "network.links.b-large.capacity"
    assert report["input_bound"]["link"] == {"link": "b-large"}
    assert report["input_bound"]["amount"] == 10


def test_case_weights_keep_the_failures_that_share_a_case(tmp_path):
    path = _write(
        tmp_path,
        """\
units: {resolution: 1}
network:
  nodes: {a: {}, b: {}}
  links:
    main: {ends: [a, b], capacity: 9}
    spare: {ends: [a, b], capacity: 4}
domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}
demands: {d: {source: a, destination: b, rate: 10}}
failures:
  mixed:
    modes:
      - {weight: 1, failures: [{links: main, probability: 0.5}]}
      - {weight: 3, failures: [{links: main}]}
questions: {fit: {type: placement, demands: d, failures: mixed}}
""",
    )
    answer = _answers(path)["fit"]
    (study,) = answer["result"]["studies"]
    healthy, cut = study["cases"]
    # The first mode has 1/4 of the weight and fails main half of the time.
    assert healthy["chance"] == "1/8"
    assert healthy["cause_weights"] == [{"causes": [], "weight": "1/8"}]
    assert cut["chance"] == "7/8"
    assert [cause["failure"] for cause in cut["causes"]] == [
        "mixed/modes/[0]/failures/[0]",
        "mixed/modes/[1]/failures/[0]",
    ]
    assert cut["cause_weights"] == [
        {"causes": [0], "weight": "1/8"},
        {"causes": [1], "weight": "3/4"},
    ]
    assert _case(answer, case=cut["index"])["rows"][0]["result"]["delivered_units"] == 4


def test_scale_searches_publish_in_case_order_and_feed_placement(tmp_path):
    model, _ = model_and_native()
    source = (
        n.write_model(model)
        + """\
  z-scaled: {type: placement, demands: ad, scale: worst}
"""
    )
    answers = _answers(_write(tmp_path, source))
    worst = answers["worst"]["result"]
    assert worst["scale"] == "3/2"
    cases = worst["studies"][0]["cases"]
    assert [case["scale"] for case in cases] == [3, "3/2", 2, "3/2", 2]
    for case in cases:
        assert not {"proof", "certificate"} & case.keys()
        probe = case["history"][case["best_probe"]]
        assert probe["scale"] == case["scale"] and probe["outcome"] == "feasible"
        assert probe["totals"] == case["totals"]
    assert answers["unreachable"]["result"]["scale"] is None
    blocked = _case(answers["unreachable"], study=1, case=1)
    assert blocked["stop_reason"] == "resolution" and blocked["best_probe"] is None
    assert not {"rows", "totals"} & blocked.keys()
    assert answers["z-scaled"]["result"]["scale"] == "3/2"


def test_failed_scale_probe_refuses_the_eligible_case():
    source = n.write_model(_crossing_tunnels()).replace(
        "type: placement", "type: max_scale\n    resolution: 1\n    up_to: 3"
    )
    source = source.replace("    max_loss: 100\n", "").replace("rate: 3", "rate: 1")
    model = n.build_model(n.read_document(source, name="crossing.yaml").data())
    request = n.ask(model, "fit")
    result = frontend.run(request, workers=1, evidence=True)
    (native,) = result.native
    assert native.scale is None and native.best is None and native.stop_reason is None
    (study,) = result.studies
    assert study.scale == (None,)
    assert study.case_outputs.failures == {
        0: n.ForwardingFailure(
            "loss_iteration",
            NOT_SETTLED,
            False,
        )
    }
    with pytest.raises(n.BoundRefused, match="did not settle at priority 0"):
        n.attach(model, request, result)


def test_verdict_records_the_plan_state_and_each_break(tmp_path):
    model = _maintenance_bounds()
    model["questions"]["every-break"] = {
        "type": "placement",
        "demands": "ac",
        "failures": "any-link",
        "max_loss": 0,
    }
    answers = _answers(_write(tmp_path, n.build_model(model)))
    state = [["swap", "links", "ab-large"], ["swap", "links", "ab-small"]]
    violated = answers["whole-swap"]
    index = violated["result"]["studies"][-1]
    assert index["state"] == state
    assert violated["verdict"] == "violated"
    assert violated["violations"] == [
        {
            "state": state,
            "study": None,
            "case": 0,
            "bound": "max_loss",
            "value": 9,
            "limit": 5,
        }
    ]
    limited = n.build_model(_maintenance_bounds(in_turn=True))
    in_turn = _answers(_write(tmp_path, limited))["whole-swap"]
    assert in_turn["verdict"] == "held" and in_turn["violations"] == []
    cuts = answers["survive-one-cut"]
    assert cuts["violations"] == [
        {
            "state": [],
            "study": "any-link",
            "case": 3,
            "bound": "max_loss",
            "value": 9,
            "limit": 5,
        }
    ]
    assert [
        (violation["study"], violation["case"], violation["value"], violation["limit"])
        for violation in answers["every-break"]["violations"]
    ] == [("any-link", case, loss, 0) for case, loss in enumerate((1, 5, 3, 9))]


def test_scopes_and_leaves_keep_sender_and_demand_identities(tmp_path):
    path = _write(
        tmp_path,
        """\
units: {resolution: 0.25}
network:
  nodes: {A: {}, T: {}}
  links: {at: {ends: [T, A], capacity: 10}}
domains:
  net:
    nodes: "**"
    meshes:
      first: {demands: d, routing: centralized_te, count: 1}
      second: {demands: e, routing: centralized_te, count: 1}
demands:
  d: {source: A, destination: T, rate: 2, priority: 0}
  e: {source: A, destination: T, rate: 7, priority: 1}
questions:
  fit: {type: placement, demands: [d, e], max_utilization: 0.5}
""",
    )
    answer = _answers(path, "--loads", "--residual")["fit"]
    assert answer["q"] == "1/4" and answer["load_basis"] == "traffic"
    case = _case(answer)
    assert [
        (row["demand"], row["result"]["delivered_units"]) for row in case["rows"]
    ] == [("d", 8), ("e", 28)]
    assert case["scopes"] == [
        {
            "scope": {"kind": "mesh", "address": f"net/{key}"},
            "offered_units": rate * 4,
            "delivered_units": rate * 4,
            "lost_capacity_units": 0,
            "lost_path_units": 0,
            "loads": {"at": {"A": rate, "T": 0}},
        }
        for key, rate in [("first", 2), ("second", 7)]
    ]
    assert [row["residual"]["at"]["A"] for row in case["rows"]] == [32, 4]
    assert case["residual"] == {"at": {"A": 4, "T": 40}}
    assert answer["violations"] == [
        {
            "state": [],
            "study": None,
            "case": 0,
            "bound": "max_utilization",
            "value": "9/10",
            "limit": "1/2",
            "edge": {"link": "at", "from": "A"},
        }
    ]
    document = n.read_answers(path.with_suffix(".json"))
    rows = document["answers"][0]["result"]["studies"][0]["registry"]["leaves"]
    rows[0]["demand"], rows[1]["demand"] = rows[1]["demand"], rows[0]["demand"]
    with pytest.raises(ValueError, match="offered units disagree with the leaves"):
        n.build_answers(document)


def test_capacity_cuts_and_failed_case_are_not_measurements(tmp_path, monkeypatch):
    from netlab_model import ForwardingFailure

    from ngraph.frontend import _bridge

    path = _write(
        tmp_path,
        """\
units: {resolution: 1}
network:
  nodes: {A: {}, B: {}}
  links: {ab: {ends: [B, A], capacity: 6}}
failures:
  cut: {links: ab, from: A}
questions:
  flow: {type: max_flow, source: [A, B], destination: B, mode: pairwise, failures: cut}
""",
    )
    answer = _answers(path, "--min-cut")["flow"]
    cut = _case(answer, case=1)
    assert cut["down"]["edges"] == [{"link": "ab", "from": "A"}]
    pair, same = cut["pairs"]
    assert pair["min_cut"] == [] and pair["result"]["delivered_units"] == 0
    assert same["min_cut"] == {"unavailable": "inapplicable"}
    assert "min_cut" not in _case(_answers(path)["flow"], case=1)["pairs"][0]

    original = _bridge._max_flows

    def fail_down(prepared, query, cases, *args):
        return tuple(
            ((), ForwardingFailure("loss_iteration", "native diagnostic"))
            if case.edges
            else answer
            for case, answer in zip(
                cases, original(prepared, query, cases, *args), strict=True
            )
        )

    monkeypatch.setattr(_bridge, "_max_flows", fail_down)
    answer = _answers(path, "--min-cut", "--edge-flows")["flow"]
    high, failed = answer["result"]["studies"][0]["cases"]
    assert high["pairs"][0]["result"]["delivered_units"] == 6
    assert failed["failed"] == {
        "kind": "loss_iteration",
        "message": "native diagnostic",
        "in_source": False,
    }
    assert "pairs" not in failed


def test_scale_range_refusal_is_measured_in_the_case_quantum(tmp_path):
    answer = _answers(
        _write(
            tmp_path,
            f"""\
units: {{resolution: 1}}
network:
  nodes: {{A: {{}}, B: {{}}}}
  links: {{ab: {{ends: [A, B], capacity: 1}}}}
domains: {{net: {{nodes: "**", forwarding: {{routing: shortest_paths}}}}}}
demands: {{d: {{source: A, destination: B, rate: {2**61}}}}}
questions: {{most: {{type: max_scale, resolution: 2, up_to: 2, demands: d}}}}
""",
        )
    )["most"]
    case = _case(answer)
    assert case["scale"] is None and case["stop_reason"] == "offer_range"
    (probe,) = case["history"]
    assert probe["scale"] == 2 and probe["outcome"] == "range"
    assert probe["totals"] is None and probe["failure"] is None
    refusal = probe["range_refusal"]
    assert refusal["label"] == "demands.d.rate" and refusal["reason"] == "amount"
    assert refusal["value"] == refusal["units"] == 2**62 and refusal["q"] == 1


def test_scale_can_stop_at_the_search_bound(tmp_path):
    case = _case(
        _answers(
            _write(
                tmp_path,
                """\
units: {resolution: 1}
network:
  nodes: {A: {}, B: {}}
  links: {ab: {ends: [A, B], capacity: 1000}}
domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}
demands: {d: {source: A, destination: B, rate: 0.00000001}}
questions: {most: {type: max_scale, resolution: 1, up_to: 1000000000, demands: d}}
""",
            )
        )["most"]
    )
    assert case["stop_reason"] == "up_to" and case["scale"] == 10**9
    assert case["rows"][0]["result"]["delivered_units"] == 10


def test_installed_mesh_cost_distribution_is_refused(tmp_path, capsys):
    path = _write(tmp_path, Path(__file__).with_name("mesh_readings.yaml").read_text())
    answer = _answers(path, "--question", "switched")["switched"]
    cases = answer["result"]["studies"][0]["cases"]
    assert len(cases) == 2
    assert all(
        "cost_distribution" not in row
        for case in cases
        for row in _case(answer, case=case["index"])["rows"]
    )

    with pytest.raises(SystemExit) as failure:
        main(
            [
                "run",
                str(path),
                "-r",
                "-",
                "--question",
                "switched",
                "--cost-distribution",
            ]
        )
    assert failure.value.code == 1
    streams = capsys.readouterr()
    assert not streams.out
    assert (
        "installed forwarding replay does not expose final path attribution"
        in streams.err
    )


@pytest.mark.parametrize(
    ("fixture", "cost", "units"), [(crossed, 5, 2), (recorded_and_ecmp, 2, 10)]
)
def test_computed_path_bins_round_trip_for_placement_and_best_scale(
    tmp_path, fixture, cost, units
):
    doc = fixture()
    doc["questions"]["most"] = {"type": "max_scale", "resolution": 0.01, "demands": "d"}
    path = _write(tmp_path, n.build_model(doc))
    answers = _answers(
        path, "--question", "placed", "--question", "most", "--cost-distribution"
    )
    assert set(answers) == {"placed", "most"}
    for answer in answers.values():
        (row,) = _case(answer)["rows"]
        assert row["result"]["delivered_units"] == units
        assert row["cost_distribution"] == {
            "kind": "delivered_by_path_cost",
            "cost_domain": "physical_network",
            "bins": [
                {"cost": cost, "physical_path_cost": cost, "delivered_units": units}
            ],
        }
    for answer in _answers(path).values():
        field = "pairs" if answer["result"]["kind"] == "replay" else "rows"
        for case in answer["result"]["studies"][0]["cases"]:
            assert all(
                "cost_distribution" not in row
                for row in _case(answer, case=case["index"])[field]
            )


def test_installed_capacity_cost_distribution_has_a_supported_reason(tmp_path):
    path = _write(
        tmp_path,
        """\
units: {resolution: 1}
network:
  nodes: {A: {}, B: {}, T: {}}
  links:
    gate: {ends: [A, B], capacity: 4}
    wire1: {ends: [B, T], capacity: 4, metric: 1}
    wire2: {ends: [B, T], capacity: 4, metric: 2}
failures: {lost: {links: wire1, effect: drop}}
questions:
  flow: {type: max_flow, source: A, destination: T, failures: lost}
""",
    )
    answer = _answers(path, "--cost-distribution")["flow"]
    (computed,) = _case(answer)["pairs"]
    (installed,) = _case(answer, case=1)["pairs"]
    assert computed["result"]["delivered_units"] == 4
    assert computed["cost_distribution"] == {
        "kind": "marginal_curve",
        "cost_domain": "physical_network",
        "bins": [{"marginal_cost": 2, "units": 4}],
    }
    assert installed["result"]["delivered_units"] == 0
    assert installed["cost_distribution"] == {"unavailable": "unsupported_model"}


def test_only_the_plan_of_a_controller_has_planned_bandwidth(tmp_path):
    path = _write(tmp_path, Path(__file__).with_name("mesh_readings.yaml").read_text())
    results = _answers(path, "--question", "reserved", "--question", "shared", "--plan")
    (reserved,) = _case(results["reserved"])["rows"]
    shared = _case(results["shared"])["rows"]
    assert reserved["result"]["plan"]["total_planned_bandwidth_units"] is None
    assert len(shared) == 2
    for row in shared:
        plan = row["result"]["plan"]
        (pair,) = plan["pairs"]
        assert plan["total_planned_bandwidth_units"] == pair["bandwidth_units"] > 0


def test_units_bound_names_the_authored_mesh_operand(tmp_path):
    path = _write(
        tmp_path,
        """\
units: {resolution: 1}
network:
  nodes: {A: {}, B: {}}
  links: {ab: {ends: [A, B], capacity: 100}}
domains:
  net:
    nodes: "**"
    meshes:
      work: {demands: d, count: 1, routing: distributed_te, min_unreserved_bandwidth: 0.125}
demands:
  d: {source: A, destination: B, rate: 10}
questions:
  fit: {type: placement, demands: d}
""",
    )
    bound = _answers(path)["fit"]["units_report"]["input_bound"]
    assert bound == {
        "label": "domains.net.meshes.work.min_unreserved_bandwidth",
        "amount": "1/8",
        "q_upper_bound": "1/8000",
        "met": False,
    }


def test_scale_best_placement_keeps_unequal_deliveries_with_their_demands(tmp_path):
    path = _write(
        tmp_path,
        """\
units: {resolution: 1}
network:
  nodes: {A: {}, B: {}}
  links: {ab: {ends: [A, B], capacity: 10}}
domains:
  net: {nodes: "**", forwarding: {routing: shortest_paths}}
demands:
  a: {source: A, destination: B, rate: 2, priority: 1}
  z: {source: A, destination: B, rate: 7, priority: 0}
questions:
  scale: {type: max_scale, resolution: 0.01, demands: [a, z]}
""",
    )
    # Above 1, the ceilings are at least 3 and 8, exceeding capacity 10.
    case = _case(_answers(path)["scale"])
    assert len(case["rows"]) == 2
    assert {
        (row["demand"], row["expansion"]): row["result"]["delivered_units"]
        for row in case["rows"]
    } == {("z", 0): 7, ("a", 0): 2}
    assert case["totals"]["delivered_units"] == 9


def test_scale_publishes_the_winning_totals_without_reducing_its_rows_again(
    tmp_path, monkeypatch
):
    from ngraph.frontend import _evidence

    def unexpected(*args):
        pytest.fail("publication reduced the winning probe again")

    monkeypatch.setattr(_evidence, "_totals", unexpected)
    model, _ = model_and_native()
    case = _case(_answers(_write(tmp_path, model), "--question", "worst")["worst"])
    assert case["totals"]["delivered_units"] == 6 * 2048
    assert case["totals"] == case["history"][case["best_probe"]]["totals"]


@pytest.mark.parametrize(
    ("rates", "failure", "delivered", "lost", "excused"),
    [
        # The link admits 4 of the 10 units, and a silent drop loses those.
        ({"ab": 10}, {"links": "ab", "effect": "drop"}, 0, 10, 0),
        # The source of one demand is down, so only the other counts.
        ({"ab": 3, "cb": 4}, {"nodes": "a"}, 4, 0, 3),
    ],
)
def test_answers_file_holds_a_case_with_lost_or_excused_traffic(
    tmp_path, rates, failure, delivered, lost, excused
):
    model = tmp_path / "model.yaml"
    document = {
        "units": {"resolution": 1},
        "network": {
            "nodes": {"a": {}, "b": {}, "c": {}},
            "links": {
                name: {"ends": list(name), "capacity": 4} for name in ("ab", "cb")
            },
        },
        "domains": {
            "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
        },
        "demands": {
            name: {"source": name[0], "destination": name[1], "rate": rate}
            for name, rate in rates.items()
        },
        "failures": {"broken": failure},
        "questions": {
            "fit": {"type": "placement", "demands": "**", "failures": "broken"}
        },
    }
    model.write_text(json.dumps(document))
    path = tmp_path / "answers.json"
    main(["run", str(model), "-r", str(path), "--quiet"])
    (answer,) = n.read_answers(path)["answers"]
    case = _case(answer, case=1)

    def total(*fields):
        return sum(row[field] for row in case["demands"] for field in fields)

    assert total("delivered_units") == case["totals"]["delivered_units"] == delivered
    assert total("lost_capacity_units", "lost_path_units") == lost
    assert total("excused_units") == excused
