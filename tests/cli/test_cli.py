"""Model CLI scheduling, answers and publication through the public commands."""

import json
import os
from decimal import ROUND_DOWN, Inexact, localcontext
from pathlib import Path

import pytest
from netlab_model import (
    ask,
    build_answers,
    model_cost,
    read_model,
    unfold_case,
    view_digest,
)

from ngraph import InputError, Outputs, frontend
from ngraph.cli import main
from tests.prepared import physical_statistics

BOTTLENECK = """
units: {resolution: 1, precision: 0.125}
network:
  nodes: {A: {attrs: {role: source, gain: 0.25}}, B: {}}
  links: {ab: {ends: [A, B], capacity: 10, attrs: {color: blue}}}
questions:
  flow: {type: max_flow, source: A, destination: B}
"""
REFUSALS = """
domains:
  net:
    nodes: "**"
    forwarding:
      routing: pinned
      routes: {r: {nodes: [A, absent, B]}}
demands:
  d: {source: A, destination: B, rate: 1}
questions:
  safe: {type: max_flow, source: A, destination: B}
  bad:
    type: placement
    demands: d
"""


@pytest.fixture
def model(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = Path("model.yaml")
    path.write_text(BOTTLENECK)
    return path


def read_answers(output):
    return build_answers(json.loads(output))["answers"]


def test_capacity_units_and_stdout(model, capsys):
    main(["run", str(model), "--workers", "1"])
    assert capsys.readouterr().out == ""
    expected = Path("model.answers.json").read_bytes()
    Path("model.answers.json").unlink()
    main(["run", "--profile", "memory", str(model), "-r", "-", "--workers", "2"])
    captured = capsys.readouterr()
    assert captured.out.encode() == expected
    assert not Path("model.answers.json").exists() and not Path("-").exists()
    assert "flow (question)" in captured.err and "peak traced memory" in captured.err
    (answer,) = read_answers(captured.out)
    assert answer["q"] == 1 and answer["rate_unit"] == "Gb/s"
    report = answer["units_report"]
    assert report["input_bound"] == {
        "label": "network.links.ab.capacity",
        "link": {"link": "ab"},
        "amount": 10,
        "q_upper_bound": "5/4",
        "met": True,
    }
    assert report["split_bound"]["q_upper_bound"] == "5/12"
    assert report["target_met"] is False and report["achieved_precision"] == "3/10"
    payload = answer["result"]
    assert payload["kind"] == "max_flow" and answer["offer"] is None
    (row,) = payload["studies"][0]["cases"][0]["pairs"]
    assert row == {
        "kind": "capacity",
        "sources": ["A"],
        "destinations": ["B"],
        "pool": None,
        "result": {
            "requested_units": None,
            "offered_units": None,
            "admitted_units": 10,
            "delivered_units": 10,
            "unadmitted_units": None,
            "source_drop_units": 0,
            "edge_drop_units": 0,
            "termination": "exhausted",
            "total_cost": 10,
        },
    }


def test_graph_and_stats_use_the_same_decimal_capacity(model, capsys):
    from fractions import Fraction

    from netlab_model import ask

    from tests.prepared import prepare_request as prepare

    model.write_text("""\
network:
  nodes: {A: {}, B: {}}
  links: {ab: {ends: [A, B], capacity: 0.1}}
questions:
  flow: {type: max_flow, source: A, destination: B}
""")
    prepared = prepare(ask(read_model(model), "flow"))
    total = physical_statistics(prepared.network).total_capacity
    assert total == Fraction(1, 10)
    assert prepared.network.link_capacity[0].tolist() == [total, total]
    main(["run", str(model), "-r", "-", "--quiet"])
    (answer,) = read_answers(capsys.readouterr().out)
    assert answer["units_report"]["input_bound"]["amount"] == "1/10"


def test_reverse_tags_and_self_pair(model, capsys):
    model.write_text(
        BOTTLENECK
        + "  self: {type: max_flow, source: A, destination: A, mode: pairwise}\n"
    )
    main(
        [
            "run",
            str(model),
            "-r",
            "-",
            "--quiet",
            "--min-cut",
            "--residual",
        ]
    )
    answers = {
        row["question"]: row["result"] for row in read_answers(capsys.readouterr().out)
    }
    (row,) = answers["self"]["studies"][0]["cases"][0]["pairs"]
    assert row["kind"] == "capacity" and row["sources"] == row["destinations"] == ["A"]
    assert row["result"]["delivered_units"] == 0
    assert row["min_cut"] == row["residual"] == {"unavailable": "inapplicable"}
    assert not Path("model.answers.json").exists()


def test_installed_before_source_is_not_a_stored_answer_dependency(model, capsys):
    model.write_text(
        BOTTLENECK.partition("questions:")[0]
        .replace("capacity: 10", "capacity: 25")
        .replace("units: {resolution: 1, precision: 0.125}", "")
        + """
domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}
demands: {d: {source: A, destination: B, rate: 10}}
questions:
  supported: {type: placement, demands: d}
  fit: {type: placement, demands: d, forwarding: {from: supported}}
"""
    )
    main(
        [
            "run",
            str(model),
            "--question",
            "fit",
            "--question",
            "fit",
            "-r",
            "-",
        ]
    )
    answer = read_answers(capsys.readouterr().out)
    assert [row["question"] for row in answer] == ["fit"]
    assert [row["result"]["scale"] for row in answer] == [1]
    (row,) = unfold_case(answer[0], 0, 0)["demands"]
    assert row == {
        "demand": "d",
        "offered_units": 1280,
        "delivered_units": 1280,
        "lost_capacity_units": 0,
        "lost_path_units": 0,
        "excused_units": 0,
    }
    main(
        [
            "run",
            str(model),
            "--question",
            "fit",
            "--profile",
            "time",
            "--no-results",
            "--quiet",
        ]
    )
    captured = capsys.readouterr()
    assert (
        captured.out == ""
        and "supported (question)" not in captured.err
        and "fit (question)" in captured.err
    )
    assert not Path("model.answers.json").exists()


def test_static_and_solver_refusals_and_atomicity(model, capsys):
    body = BOTTLENECK.partition("questions:")[0] + REFUSALS
    model.write_text(body)
    destination = Path("saved.json")
    previous = b"older answer\x00\xff"
    destination.write_bytes(previous)
    with pytest.raises(SystemExit) as error:
        main(["run", str(model), "--results", str(destination), "--quiet"])
    assert error.value.code == 1 and destination.read_bytes() == previous
    captured = capsys.readouterr()
    assert captured.out == "" and "one leaf node, got 'absent'" in captured.err
    line = next(i for i, row in enumerate(body.splitlines(), 1) if "absent" in row)
    col = body.splitlines()[line - 1].index("absent") + 1
    assert f"model.yaml:{line}:{col}" in captured.err
    main(
        [
            "run",
            str(model),
            "--question",
            "safe",
            "--results",
            str(destination),
            "--quiet",
        ]
    )
    (answer,) = read_answers(destination.read_text())
    assert answer["question"] == "safe"
    model.write_text(body.replace("type: placement", "type: typo"))
    previous = destination.read_bytes()
    with pytest.raises(SystemExit) as error:
        main(
            [
                "run",
                str(model),
                "--question",
                "safe",
                "--results",
                str(destination),
                "--quiet",
            ]
        )
    assert error.value.code == 1 and destination.read_bytes() == previous
    assert "undeclared question type 'typo'" in capsys.readouterr().err


@pytest.mark.parametrize("selection", [[], ["--question", "z-timed"]])
def test_time_question_refuses_the_run_before_solving_or_staging(
    model, capsys, monkeypatch, selection
):
    from ngraph import cli
    from ngraph.frontend import _answers

    model.write_text(
        BOTTLENECK
        + """\
  z-timed: {type: loss_over_time, demands: d, horizon: 1}
domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}
demands: {d: {source: A, destination: B, rate: 1}}
"""
    )
    destination = Path("saved.json")
    destination.write_bytes(b"previous")

    def unexpected(*args, **kwargs):
        pytest.fail("the CLI started a question or opened an output stage")

    with monkeypatch.context() as patch:
        patch.setattr(_answers, "ask", unexpected)
        patch.setattr(cli, "_run_output", unexpected)
        with pytest.raises(SystemExit) as caught:
            main(
                [
                    "run",
                    str(model),
                    "--profile",
                    "time",
                    "-r",
                    str(destination),
                    *selection,
                ]
            )
        assert caught.value.code == 1
    assert capsys.readouterr() == (
        "",
        "Question 'z-timed': NetGraph does not answer time questions.\n",
    )
    assert destination.read_bytes() == b"previous"

    main(["run", str(model), "--question", "flow", "-r", "-", "--workers", "1"])
    (answer,) = read_answers(capsys.readouterr().out)
    assert answer["question"] == "flow"


def test_atomic_replacement_failure_preserves_existing_file(model, monkeypatch, capsys):
    destination = Path("old.answers.json")
    destination.write_text("old")

    def fail(source, target):
        assert Path(source).parent.resolve() == destination.parent.resolve()
        assert (
            target == destination
            and json.loads(Path(source).read_text())["schema"] == "netlab-answers/10"
        )
        raise OSError("forced replacement error")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail)
        with pytest.raises(SystemExit) as error:
            main(["run", str(model), "--results", str(destination)])
    assert error.value.code == 1 and destination.read_text() == "old"
    assert "forced replacement error" in capsys.readouterr().err
    assert list(Path.cwd().glob(".old.answers.json.*")) == []
    main(["run", str(model), "--results", str(destination)])
    assert json.loads(destination.read_text())["answers"][0]["question"] == "flow"


def test_two_offers_keep_their_own_outputs(model, capsys):
    model.write_text(
        BOTTLENECK.partition("questions:")[0].replace("capacity: 10", "capacity: 40")
        + """
domains: {net: {nodes: "**", meshes: {te: {routing: centralized_te, demands: d, count: 2, prefer_headroom: true}}}}
demands:
  d: {source: A, destination: B, rate: 10, mode: pairwise}
questions:
  small: {type: placement, demands: d, scale: 0.3}
  big: {type: placement, demands: d}
"""
    )
    main(
        [
            "run",
            str(model),
            "-r",
            "-",
            "--edge-flows",
            "--by-tunnel",
            "--plan",
        ]
    )
    answers = read_answers(capsys.readouterr().out)
    for answer, offer, shares in zip(answers, (10, 3), ([5, 5], [2, 1]), strict=True):
        reading = unfold_case(answer, 0, 0)
        (row,) = reading["rows"]
        assert row["result"]["delivered_units"] == offer
        assert [
            tunnel["delivered_units"] for tunnel in row["result"]["by_tunnel"]
        ] == shares
        assert reading["edge_flows"] == {"ab": {"A": offer, "B": 0}}
        plan = row["result"]["plan"]
        assert plan["design_demand_units"] == offer
        (pair,) = plan["pairs"]
        assert (pair["tunnel_count"], pair["tunnels_up"]) == (2, 2)
        assert pair["bandwidth_units"] == pair["design_demand_units"] == offer


def test_inspect_shows_resolved_equipment_and_hierarchy(capsys):
    path = (
        Path(__file__).resolve().parents[1]
        / "frontend"
        / "fixtures"
        / "documentation"
        / "cost.yaml"
    )
    main(["inspect", str(path), "--detail", "--quiet"])
    output = capsys.readouterr().out
    assert (
        "site1  1 node  0 internal links  0 Gb/s  1 external link  100 Gb/s" in output
    )
    assert (
        "site2  2 nodes  0 internal links  0 Gb/s  1 external link  100 Gb/s" in output
    )
    assert "wan  site1/r  site2/r  100 Gb/s  metric 1" in output
    assert "Total  capex 93600  power 1008 W  max 1310 W" in output
    assert "\n  Hardware checks are not performed.\n" in output
    model = read_model(path)
    cost = model_cost(model)
    assert (cost.capex, cost.power, cost.power_max) == (
        93600,
        1008,
        1310,
    )
    lines = output.splitlines()
    for item in cost.installed:
        node = model.nodes.addresses[item.node]
        component = model.components.addresses[item.component]
        assert any(node in line and component in line for line in lines), (
            node,
            component,
        )


def test_failed_case_refuses_a_bound_and_keeps_only_the_diagnostic(model, capsys):
    from netlab_model import write_model

    from tests.frontend.test_placement_requests import NOT_SETTLED, _crossing_tunnels

    bounded = write_model(_crossing_tunnels(partial=True))
    model.write_text(bounded)
    with pytest.raises(SystemExit) as error:
        main(
            [
                "run",
                str(model),
                "--question",
                "fit",
                "-r",
                "-",
                "--quiet",
            ]
        )
    refused = capsys.readouterr()
    assert error.value.code == 1 and refused.out == ""
    assert NOT_SETTLED in refused.err
    assert not Path("model.answers.json").exists()
    model.write_text(
        "\n".join(
            line
            for line in bounded.splitlines()
            if not line.strip().startswith("max_loss:")
        )
    )
    main(["run", str(model), "--question", "fit", "-r", "-", "--quiet"])
    (answer,) = read_answers(capsys.readouterr().out)
    assert answer["question"] == "fit"
    assert "verdict" not in answer and "violations" not in answer
    healthy, failed = (unfold_case(answer, 0, index) for index in (0, 1))
    assert healthy["demands"][0]["delivered_units"] == 2
    assert failed["circuits"] == [
        {"link": {"link": "e0"}, "carrier": "first", "down": 1}
    ]
    assert failed["failed"] == {
        "kind": "loss_iteration",
        "message": NOT_SETTLED,
        "in_source": False,
    }
    assert not {"demands", "rows", "totals"} & failed.keys()


def test_cost_uses_the_module_amount_past_binary64_range(model):
    model.write_text(
        f"""
units: {{resolution: 1}}
components: {{Max: {{capex: {10**308}, power: 0, power_max: 0}}}}
network:
  nodes:
    A: {{hardware: {{component: Max}}}}
    B: {{hardware: {{component: Max}}}}
"""
    )
    assert model_cost(read_model(model)).capex == 2 * 10**308


@pytest.mark.parametrize("use_producer", [False, True])
def test_replay_preserves_dense_directional_loads(model, capsys, use_producer):
    from tests.frontend.test_given_table import _INPUT

    model.write_text(_INPUT.split("results:")[0])
    digest = view_digest(read_model(model))
    model.write_text(
        "units: {resolution: 1}\n"
        + _INPUT.replace("DIGEST", digest).replace(
            "HOPS",
            "[{link: mid}, {link: fan, from: s, to: z}, {link: fan, from: s, to: a}]",
        )
    )
    question = "fit"
    if use_producer:
        question = "kept"
        model.write_text(
            model.read_text()
            + "  kept: {type: placement, demands: traffic, forwarding: {from: fit}}\n"
        )
    main(["run", str(model), "-r", "-", "--quiet", "--question", question])
    document = build_answers(json.loads(capsys.readouterr().out))
    (answer,) = document["answers"]
    assert answer["solver"] == "netgraph"
    assert answer["q"] == 1
    assert set(document["provenance"]["versions"]) == {
        "netlab-model",
        "ngraph",
        "netgraph-core",
    }
    payload = answer["result"]
    assert payload["kind"] == "replay"
    state = payload["studies"][0]["cases"][0]
    assert state["edge_flows"] == {
        "fan": [
            {"from": "a", "to": "s", "units": 0},
            {"from": "s", "to": "a", "units": 1},
            {"from": "s", "to": "z", "units": 1},
            {"from": "z", "to": "s", "units": 0},
        ],
        "mid": {"m": 0, "s": 1},
    }
    assert answer["load_basis"] == "traffic"
    assert state["digest_check"]["verified"] is True
    (demand,) = state["demands"]
    assert (
        demand["offered_units"],
        demand["delivered_units"],
        demand["dropped_units"],
    ) == (3, 1, 2)

    request = ask(read_model(model), question)
    with pytest.raises(InputError) as refused:
        frontend.run(request, outputs=Outputs(cost=True), evidence=True)
    assert refused.value.path == ("outputs", "cost")
    assert refused.value.value is True
    assert refused.value.reason == "cannot publish for a recorded table"

    with pytest.raises(SystemExit) as caught:
        main(["run", str(model), "-r", "-", "--question", question, "--cost"])
    assert caught.value.code == 1
    assert capsys.readouterr() == (
        "",
        f"Question {question!r}: cannot publish --cost for a recorded table\n",
    )


def test_question_group_refused_only_when_selected(model, capsys):
    model.write_text(
        BOTTLENECK
        + """\
  grp:
    questions:
      first: {type: max_flow, source: A, destination: B}
      second: {type: max_flow, source: B, destination: A}
"""
    )
    main(["inspect", str(model), "--quiet"])
    output = capsys.readouterr().out
    assert "grp/first" in output and "grp/second" in output
    main(["run", str(model), "--question", "flow", "-r", "-", "--quiet"])
    (answer,) = read_answers(capsys.readouterr().out)
    assert answer["question"] == "flow"
    with pytest.raises(SystemExit) as error:
        main(["run", str(model), "--question", "grp", "--no-results", "--quiet"])
    assert error.value.code == 1
    assert "ask each question that 'grp' holds (model.yaml:" in capsys.readouterr().err


def test_controller_members_and_dead_caps(tmp_path, capsys):
    source = Path(__file__).with_name("controller.yaml").read_text()
    path = tmp_path / "controller.yaml"
    answers = []
    for scope in ("group", "next_hop"):
        path.write_text(source.replace("SCOPE", scope))
        main(["run", str(path), "-r", "-", "--quiet"])
        (answer,) = read_answers(capsys.readouterr().out)
        answers.append(answer)
    grouped, nexthop = answers
    members = [
        {
            "edge": {"link": "sa", "from": "edge[1]"},
            "weight": 1,
        },
        {
            "edge": {"link": "sb", "from": "edge[1]"},
            "weight": 1,
        },
    ]
    table = {
        "destination": "edge[2]",
        "programmed": [{"router": "edge[1]", "members": members}],
        "source_weights": None,
    }
    assert grouped["question"] == nexthop["question"] == "fit"
    assert grouped["result"]["controller"] == nexthop["result"]["controller"] == [table]

    def caps(answer):
        cases = answer["result"]["studies"][0]["cases"]
        assert [row["link"] for row in cases[1]["down"]["links"]] == ["sa"]
        return [
            unfold_case(answer, 0, index)["dead_caps"] for index in range(len(cases))
        ]

    assert caps(grouped) == [
        [],
        [
            {
                "destination": "edge[2]",
                "router": "edge[1]",
                "forwarding_group": "hop",
                "group": 0,
                "cap": "1/2",
            }
        ],
    ]
    assert caps(nexthop) == [{"unavailable": "scope"}] * 2


@pytest.mark.skipif(os.name != "posix", reason="passes a closed POSIX pipe")
def test_closed_stdout_does_not_publish_a_file(model):
    import subprocess
    import sys

    destination = Path("answers.json")
    destination.write_bytes(b"previous")
    reader, writer = os.pipe()
    os.close(reader)
    try:
        process = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "ngraph",
                "run",
                str(model),
                "-r",
                "-",
                "--quiet",
            ],
            stdout=writer,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        )
    finally:
        os.close(writer)
    assert process.returncode == 1
    assert "Broken pipe" in process.stderr and "Exception ignored" not in process.stderr
    assert destination.read_bytes() == b"previous"
    assert not Path("model.answers.json").exists()


@pytest.mark.skipif(os.name != "posix", reason="uses a nonblocking POSIX pipe")
@pytest.mark.parametrize("unbuffered", [False, True])
@pytest.mark.parametrize("initially_full", [False, True])
def test_nonblocking_stdout_resumes_and_publishes_all_bytes(
    model, initially_full, unbuffered
):
    import select
    import subprocess
    import sys

    model.write_text(
        BOTTLENECK
        + "".join(
            f"  flow-{i}: {{type: max_flow, source: A, destination: B}}\n"
            for i in range(160)
        )
    )
    main(["run", str(model), "--workers", "1", "--quiet"])
    expected = Path("model.answers.json").read_bytes()
    assert len(expected) > 131072
    script = """
import sys
import ngraph.cli as cli

copy = cli._copy_stdout
def ready(output):
    print("copying", file=sys.stderr, flush=True)
    copy(output)
cli._copy_stdout = ready
cli.main(["run", "model.yaml", "--workers", "1", "--quiet", "-r", "-"])
"""
    reader, writer = os.pipe()
    prefix_size = 0
    with os.fdopen(reader, "rb") as stream:
        try:
            os.set_blocking(writer, False)
            if initially_full:
                try:
                    while True:
                        prefix_size += os.write(writer, b"!" * 4096)
                except BlockingIOError:
                    assert 0 < prefix_size < len(expected)
            flags = ["-u"] if unbuffered else []
            process = subprocess.Popen(
                [sys.executable, "-B", *flags, "-c", script],
                stdout=writer,
                stderr=subprocess.PIPE,
            )
        finally:
            os.close(writer)
        with process:
            try:
                assert process.stderr is not None
                assert select.select([process.stderr], [], [], 10)[0]
                assert process.stderr.readline() == b"copying\n"
                try:
                    process.wait(timeout=0.25)
                except subprocess.TimeoutExpired:
                    pass
                actual = stream.read()
                assert process.wait(timeout=10) == 0, process.stderr.read()
            finally:
                if process.poll() is None:
                    process.kill()
    assert actual == b"!" * prefix_size + expected


def test_stdout_drains_pending_caller_bytes_and_text_first(model):
    import subprocess
    import sys

    main(["run", str(model), "--quiet"])
    expected = Path("model.answers.json").read_bytes()
    script = """
import sys
from ngraph.cli import main
sys.stdout.buffer.write(b"caller bytes\\n")
print("caller text")
main(["run", "model.yaml", "--quiet", "-r", "-"])
"""
    environment = dict(os.environ, PYTHONIOENCODING="utf-8")
    environment.pop("PYTHONUNBUFFERED", None)
    result = subprocess.run(
        [sys.executable, "-B", "-c", script],
        capture_output=True,
        check=True,
        env=environment,
        timeout=10,
    )
    assert result.stdout == b"caller bytes\ncaller text\n" + expected


@pytest.mark.skipif(os.name != "posix", reason="passes a closed POSIX pipe")
def test_pending_stdout_with_closed_reader_exits_one(model):
    import subprocess
    import sys

    script = """
from ngraph.cli import main
print("caller text")
main(["run", "model.yaml", "--quiet", "-r", "-"])
"""
    environment = dict(os.environ, PYTHONIOENCODING="utf-8")
    environment.pop("PYTHONUNBUFFERED", None)
    reader, writer = os.pipe()
    os.close(reader)
    try:
        result = subprocess.run(
            [sys.executable, "-B", "-c", script],
            stdout=writer,
            stderr=subprocess.PIPE,
            text=True,
            env=environment,
            timeout=10,
        )
    finally:
        os.close(writer)
    assert result.returncode == 1
    assert "Broken pipe" in result.stderr
    assert "Exception ignored" not in result.stderr


@pytest.mark.skipif(os.name != "posix", reason="uses POSIX process signals")
@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM"])
def test_signal_during_write_cleans_stage(model, name):
    import select
    import signal
    import subprocess
    import sys

    destination = Path("answers.json")
    destination.write_bytes(b"previous")
    script = """
import signal
import sys
from ngraph.cli import main
from ngraph.frontend import _answers
def pause(*args, output, **kwargs):
    output.write("partial")
    output.flush()
    print("ready", file=sys.stderr, flush=True)
    signal.pause()
_answers.execute = pause
main(["run", "model.yaml", "--results", "answers.json", "--quiet"])
"""
    with subprocess.Popen(
        [sys.executable, "-B", "-c", script], stderr=subprocess.PIPE, text=True
    ) as process:
        try:
            assert process.stderr is not None
            assert select.select([process.stderr], [], [], 5)[0]
            assert process.stderr.readline() == "ready\n"
            (stage,) = Path.cwd().glob(".answers.json.*.tmp")
            assert stage.read_bytes() == b"partial"
            process.send_signal(getattr(signal, name))
            assert process.wait(timeout=5) == 130
            assert process.stderr.read() == "Interrupted\n"
        finally:
            if process.poll() is None:
                process.kill()
    assert destination.read_bytes() == b"previous"
    assert not stage.exists()


def test_inspect_counts_both_directions_of_a_link(model, capsys):
    # The mean of the two directions, as in the statistics: 5 inside, 1.5 out.
    model.write_text("""\
network:
  nodes:
    site: {nodes: {A: {}, B: {}}}
    C: {}
  links:
    ab: {ends: [site/A, site/B], capacity: {site/A: 7, site/B: 3}}
    bc: {ends: [site/B, C], capacity: {site/B: 0, C: 3}}
""")
    main(["inspect", str(model), "--quiet"])
    output = capsys.readouterr().out
    assert "site  2 nodes  1 internal link  5 Gb/s  1 external link  1.5 Gb/s" in output
    assert "<root>  3 nodes  2 internal links  6.5 Gb/s" in output
    assert "2 links  6.5 Gb/s link capacity" in output


def test_inspect_does_not_depend_on_the_caller_decimal_context(model, capsys):
    model.write_text("""\
network:
  nodes: {A: {}, B: {}}
  links: {ab: {ends: [A, B], capacity: 0.1234567890123456}}
""")
    with localcontext() as context:
        context.rounding = ROUND_DOWN
        context.traps[Inexact] = True
        main(["inspect", str(model), "--quiet"])
    assert "1 internal link  0.123456789012346 Gb/s" in capsys.readouterr().out


def test_inspect_formats_decimals_consistently(model, capsys):
    model.write_text("""\
components: {Box: {capex: 0.1, power: 0.2, power_max: 0.3}}
network:
  nodes:
    site:
      nodes:
        A: {hardware: {component: Box}}
        B: {}
        C: {}
  links:
    ab: {ends: [site/A, site/B], capacity: 0.1}
    ac: {ends: [site/A, site/C], capacity: 0.2}
""")
    main(["inspect", str(model), "--detail", "--quiet"])
    output = capsys.readouterr().out
    assert "site  3 nodes  2 internal links  0.3 Gb/s" in output
    assert "ab  site/A  site/B  0.1 Gb/s" in output
    assert "ac  site/A  site/C  0.2 Gb/s" in output
    assert "2 links  0.3 Gb/s link capacity" in output
    assert "capex 0.1  power 0.2 W" in output


def test_units_report_names_model_rate_and_demands(model, capsys):
    model.write_text(
        BOTTLENECK.partition("questions:")[0]
        + """\
domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}
demands:
  small: {source: A, destination: B, rate: 0.125}
  larger: {source: A, destination: B, rate: 1}
questions:
  fit: {type: placement, demands: '**'}
"""
    )
    main(["run", str(model), "-r", "-", "--quiet"])
    (answer,) = read_answers(capsys.readouterr().out)
    report = answer["units_report"]
    assert "scope" not in report
    assert report["input_bound"] == {
        "label": "demands.small.rate",
        "demand": "small",
        "amount": "1/8",
        "q_upper_bound": "1/64",
        "met": False,
    }
    assert report["split_bound"]["group"] == {"demands": ["larger", "small"]}


@pytest.mark.parametrize(
    "arguments",
    [
        ["--stdout"],
        ["--profile-memory"],
        ["--profile"],
        ["--workers", "0"],
    ],
)
def test_bad_options_exit_two(model, capsys, arguments):
    with pytest.raises(SystemExit) as caught:
        main(["run", *arguments, str(model)])
    assert caught.value.code == 2
    assert capsys.readouterr().out == ""


def test_every_run_argument_has_help(capsys):
    with pytest.raises(SystemExit) as caught:
        main(["run", "-h"])
    assert caught.value.code == 0
    help_text = capsys.readouterr().out
    _, positional = help_text.split("positional arguments:\n", 1)
    model_line, _, options = positional.partition("\noptions:\n")
    assert model_line.split()[:2] == ["model", "Model"]
    options = options.splitlines()
    for line, following in zip(options, [*options[1:], ""], strict=False):
        if line.startswith("  -"):
            assert "  " in line[2:] or following.startswith(" " * 8)


def test_late_publication_refusal_keeps_previous_file_and_empty_stdout(model, capsys):
    model.write_text(
        BOTTLENECK
        + """\
  z-late: {type: placement, demands: d}
domains:
  net:
    nodes: "**"
    forwarding:
      routing: pinned
      routes: {r: {nodes: [A, absent, B]}}
demands: {d: {source: A, destination: B, rate: 1}}
"""
    )
    previous = Path("previous.json")
    previous.write_bytes(b"untouched")
    for destination in (str(previous), "new/nested/result.json", "-"):
        with pytest.raises(SystemExit) as caught:
            main(["run", "--profile", "time", str(model), "-r", destination])
        assert caught.value.code == 1
        captured = capsys.readouterr()
        assert captured.out == "" and "flow (question)" in captured.err
        assert "one leaf node, got 'absent'" in captured.err
        assert previous.read_bytes() == b"untouched"
        assert not Path("new").exists() and not Path("-").exists()


def test_two_worker_budgets_publish_the_same_multiple_cases(model, capsys):
    model.write_text(
        """\
units: {resolution: 1}
network:
  nodes: {A: {}, B: {}}
  links:
    ab: {ends: [A, B], capacity: 10}
    small: {ends: [A, B], capacity: 2}
failures: {cut: {links: '**', any: 1}}
questions:
  flow: {type: max_flow, source: A, destination: B, failures: [cut]}
"""
    )
    for workers in ("1", "2"):
        main(
            [
                "run",
                "--profile",
                "time",
                str(model),
                "--workers",
                workers,
                "-r",
                workers,
            ]
        )
        assert "flow (question)" in capsys.readouterr().err
    assert Path("1").read_bytes() == Path("2").read_bytes()
    (answer,) = read_answers(Path("2").read_text())
    cases = answer["result"]["studies"][0]["cases"]
    assert [case["pairs"][0]["result"]["delivered_units"] for case in cases] == [
        12,
        2,
        10,
    ]
