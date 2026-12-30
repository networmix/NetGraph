"""Path delays and bounds from authored model through to attached answers."""

from dataclasses import replace
from fractions import Fraction as F
from importlib.metadata import version
from pathlib import Path

import netlab_model as n
import pytest
import yaml

from ngraph import Outputs, frontend
from ngraph.analysis import delays, placement
from ngraph.cli import main
from tests.frontend.test_path_cost_distribution import document, recorded_and_ecmp
from tests.frontend.test_placement_requests import _crossing_tunnels
from tests.prepared import prepare_request

SUMMARY = Path(__file__).parent / "fixtures" / "delay-bound.yaml"
QUESTION = "ny-chi-10ms"
HISTOGRAM = Outputs(delay_distribution=True)
VERSIONS = {p: version(p) for p in ("ngraph", "netgraph-core")}


def _histogram(*bins, position=0, expansion=0):
    return n.OutputRow(
        position,
        expansion,
        n.DeliveredByPathDelay(tuple(n.PathDelayBin(*row) for row in bins)),
    )


@pytest.mark.parametrize("histogram", [False, True])
def test_summary_all_eight_cases_attach_and_publish(histogram, tmp_path):
    model = n.read_model(SUMMARY)
    request = n.ask(model, QUESTION)
    result = frontend.run(
        request, workers=2, evidence=True, outputs=Outputs(delay_distribution=histogram)
    )
    answer = n.attach(model, request, result)
    assert answer.q == 1
    assert answer.verdict == "violated"
    assert [
        (v.case, v.study, v.state, v.bound, v.key, v.value, v.limit)
        for v in answer.violating
    ] == [
        (case, "cable-cut", (), "max_delay", 0, value, F(1, 20))
        for case, value in ((3, 1), (5, F(1, 2)), (6, 1))
    ]

    # Three cable routes take 1300/200, 1360/200 and 2500/200 ms. Each
    # surviving cheapest route gets all 80 units, or 40 each on a tie.
    cle, pit, atl = ((F(13, 2), 80),), ((F(34, 5), 80),), ((F(25, 2), 80),)
    bins = (cle, cle, pit, (), cle, ((F(34, 5), 40), (F(25, 2), 40)), atl, cle)
    within = (80, 80, 80, 0, 80, 40, 0, 80)
    delivered = (80, 80, 80, 0, 80, 80, 80, 80)
    cuts = (
        (),
        ("ATL",),
        ("ATL", "CLE"),
        ("ATL", "CLE", "PIT"),
        ("ATL", "PIT"),
        ("CLE",),
        ("CLE", "PIT"),
        ("PIT",),
    )
    (study,) = answer.studies
    assert result.studies[0].delay_within == tuple((value,) for value in within)
    for i, (count, arrived, paths) in enumerate(
        zip(within, delivered, bins, strict=True)
    ):
        assert study.delay_within(i) == (n.DelayWithin(0, 10, count, arrived, 80),)
        assert study.output("delay_distribution", i) == (
            (_histogram(*paths),) if histogram else None
        )
    for field in ("by_source", "edge_flows", "plan", "loads"):
        assert getattr(result.native.outputs, field) is None
    assert (result.native.outputs.delay_distribution is not None) == histogram

    path = tmp_path / "answers.json"
    main(
        [
            "run",
            str(SUMMARY),
            "-r",
            str(path),
            "--quiet",
            "--workers",
            "1",
            *(["--delay-distribution"] if histogram else []),
        ]
    )
    (saved,) = n.read_answers(path)["answers"]
    assert saved["verdict"] == answer.verdict
    assert saved["violations"] == [
        {
            "case": case,
            "study": "cable-cut",
            "state": [],
            "bound": "max_delay",
            "key": 0,
            "value": value,
            "limit": "1/20",
        }
        for case, value in ((3, 1), (5, "1/2"), (6, 1))
    ]
    block = saved["result"]
    assert block["time_unit"] == "ms" and block["delay_percentile"] == 95
    assert block["delay_bounds"] == [{"key": 0, "limit": 10, "demands": ["ny-chi"]}]
    (saved_study,) = block["studies"]
    assert len(saved_study["cases"]) == 8
    for i in range(len(saved_study["cases"])):
        case = n.unfold_case(saved, 0, i)
        assert case["index"] == i
        assert F(case["chance"]) == F(49, 50) ** (3 - len(cuts[i])) * F(1, 50) ** len(
            cuts[i]
        )
        assert tuple(c["element"]["physical"] for c in case["causes"]) == tuple(
            "NYC-" + c for c in cuts[i]
        )
        assert case["delay_within"] == [
            {
                "key": 0,
                "within": within[i],
                "delivered": delivered[i],
                "offered": 80,
            }
        ]
        (row,) = case["rows"]
        if histogram:
            assert row["delay_distribution"] == {
                "kind": "delivered_by_path_delay",
                "bins": [
                    {"delay": str(delay), "delivered_units": units}
                    for delay, units in bins[i]
                ],
            }
        else:
            assert "delay_distribution" not in row


def test_overlapping_groups_count_all_and_only_their_leaves(monkeypatch):
    doc = document(
        {"ab": ("B", "A", 10, 1), "ac": ("A", "C", 10, 1), "xy": ("X", "Y", 10, 1)},
        {"unselected": ("X", "Y", 5)},
        {"routing": "shortest_paths", "admission": "controlled"},
    )
    doc["units"] = {"time": "s", "resolution": 0.5}
    doc["network"]["links"]["ab"]["delay"] = {"A": 0.1, "B": 6}
    doc["network"]["links"]["ac"]["delay"] = 2
    doc["network"]["links"]["xy"]["delay"] = 0
    doc["demands"]["unselected"]["priority"] = 0
    doc["demands"]["gold"] = {
        "demands": {
            "multi": {
                "source": "A",
                "destination": ["B", "C"],
                "rate": 3,
                "mode": "pairwise",
                "priority": 2,
            },
            "reverse": {"source": "B", "destination": "A", "rate": 2, "priority": 1},
        }
    }
    question = doc["questions"]["placed"]
    question.update(
        max_delay=[
            {"demands": "gold/*", "limit": 0.1},
            {"demands": "gold/multi", "limit": 2},
        ],
        delay_percentile=60,
    )
    model = n.build_model(doc)
    request = n.ask(model, "placed")
    assert tuple(model.demands.address(request.demands.rows)) == (
        "unselected",
        "gold/reverse",
        "gold/multi",
    )
    assert request.delay_bounds == (
        n.DemandBound(0, F(1, 10), (1, 2)),
        n.DemandBound(1, 2, (2,)),
    )
    result = frontend.run(request, outputs=HISTOGRAM, workers=1, evidence=True)
    answer = n.attach(model, request, result)
    (study,) = answer.studies
    assert study.output("delay_distribution", 0) == (
        _histogram((0, 10)),
        _histogram((6, 4), position=1),
        _histogram((F(1, 10), 3), position=2),
        _histogram((2, 3), position=2, expansion=1),
    )
    (saved,) = n.project_answers(model, [answer], versions=VERSIONS)["answers"]
    assert saved["result"]["delay_bounds"] == [
        {"key": 0, "limit": "1/10", "demands": ["gold/reverse", "gold/multi"]},
        {"key": 1, "limit": 2, "demands": ["gold/multi"]},
    ]

    def unexpected(*args):
        pytest.fail("the bound must not construct a histogram cell")

    monkeypatch.setattr(delays, "DeliveredByPathDelay", unexpected)
    result = frontend.run(request, workers=1)
    answer = n.attach(model, request, result)
    assert answer.q == F(1, 2)
    assert answer.verdict == "violated"
    assert [(v.key, v.value, v.limit) for v in answer.violating] == [
        (0, F(7, 10), F(2, 5))
    ]
    assert answer.studies[0].delay_within(0) == (
        n.DelayWithin(0, F(1, 10), 3, 10, 10),
        n.DelayWithin(1, 2, 6, 6, 6),
    )


def test_bound_and_histogram_ask_core_for_the_same_readings(monkeypatch):
    doc = yaml.safe_load(SUMMARY.read_text())
    doc["network"]["nodes"].update(X={}, Y={})
    doc["network"]["links"]["xy"] = {"ends": ["X", "Y"], "capacity": 10, "delay": 1}
    doc["demands"]["extra"] = {
        "source": "X",
        "destination": "Y",
        "rate": 1,
        "priority": 0,
    }
    doc["demands"]["ny-chi"]["priority"] = 1
    model = n.build_model(doc)
    request = n.ask(model, QUESTION)
    unbounded = replace(request, delay_bounds=(), delay_percentile=None)
    real = placement.ngc.OutputOptions
    calls = []

    def observe(**options):
        calls.append(tuple(options[k] for k in ("edge_flows", "by_source", "program")))
        return real(**options)

    monkeypatch.setattr(placement.ngc, "OutputOptions", observe)
    for selected, outputs, priorities in (
        (request, Outputs(), (False, True)),
        (unbounded, HISTOGRAM, (True, True)),
        (unbounded, Outputs(), (False, False)),
    ):
        calls.clear()
        frontend.run(selected, outputs=outputs, workers=1)
        assert calls == [(enabled,) * 3 for enabled in priorities] * 8


def _split_after_cut_document(limit):
    doc = document(
        {
            "sa": ("S", "A", 2, 1),
            "sb": ("S", "B", 1, 1),
            "am": ("A", "M", 2, 1),
            "bm": ("B", "M", 1, 1),
            "mc": ("M", "C", 2, 1),
            "md": ("M", "D", 1, 1),
            "ct": ("C", "T", 2, 1),
            "dt": ("D", "T", 1, 1),
            "st": ("S", "T", 3, 1),
        },
        {"d": ("S", "T", 3)},
        {"routing": "shortest_paths", "allocation": "equal", "admission": "controlled"},
    )
    for wire, delay in zip(
        doc["network"]["links"].values(), (1, 3, 0, 0, 2, 5, 0, 0, 1), strict=True
    ):
        wire["delay"] = delay
    doc["questions"]["placed"].update(max_delay=limit, failures="cut")
    doc["failures"] = {"cut": {"links": "st", "probability": 0.5}}
    return doc


def _ask_placement(doc, path):
    path.write_text(yaml.safe_dump(doc))
    model = n.read_model(path)
    return model, n.ask(model, "placed")


def _split_after_cut(limit, path):
    return _ask_placement(_split_after_cut_document(limit), path)


@pytest.mark.parametrize(
    ("count", "causes"),
    [
        (1, "([down 'risk/z1' in failure 'cut'] or [down 'risk/z2' in failure 'cut'])"),
        (2, "(down 'risk/z1' in failure 'cut' and down 'risk/z2' in failure 'cut')"),
    ],
)
def test_histogram_refusal_distinguishes_alternatives_and_joint_causes(
    count, causes, tmp_path
):
    doc = _split_after_cut_document(4)
    doc["domains"]["risk"] = {
        "domains": {name: {"links": "st", "failure": {}} for name in ("z1", "z2")}
    }
    doc["failures"] = {"cut": {"domains": ["risk/z1", "risk/z2"], "any": count}}
    _, request = _ask_placement(doc, tmp_path / "causes.yaml")
    with pytest.raises(n.Refused) as refused:
        frontend.run(request, workers=1, outputs=HISTOGRAM)
    (issue,) = refused.value.refusals
    assert issue.places[0].key_path == ("questions", "placed")
    assert issue.message.startswith(
        "question 'placed', study 0, case 1: demand 'd': ambiguous:"
    )
    assert issue.message.endswith(causes)


@pytest.mark.parametrize(
    ("percentile", "verdict"), [(95, "held"), (98, "ambiguous"), (99, "violated")]
)
def test_uncertain_delay_count_can_decide_bound(tmp_path, percentile, verdict):
    doc = _split_after_cut_document(4)
    doc["network"]["nodes"].update(X={}, Y={})
    doc["network"]["links"]["xy"] = {
        "ends": ["X", "Y"],
        "capacity": 95,
        "delay": 1,
    }
    doc["demands"]["always"] = {"source": "X", "destination": "Y", "rate": 95}
    doc["questions"]["placed"].update(demands="**", delay_percentile=percentile)
    model, request = _ask_placement(doc, tmp_path / "decidable.yaml")
    result = frontend.run(request, workers=1, evidence=True)
    if verdict == "ambiguous":
        entry = result.studies[0].delay_within[1][0]
        assert isinstance(entry, n.DelayRefusal)
        assert entry.kind == "ambiguous" and "96 to 97" in entry.message
        with pytest.raises(n.BoundRefused):
            n.attach(model, request, result)
        return
    assert result.studies[0].delay_within == ((98,), ((96, 97),))
    answer = n.attach(model, request, result)
    assert answer.verdict == verdict
    expected_violations = ((F(1, 98), F(1, 49)),) if verdict == "violated" else ()
    assert tuple(item.value for item in answer.violating) == expected_violations
    (reading,) = answer.studies[0].delay_within(1)
    assert (reading.within, reading.delivered, reading.offered) == ((96, 97), 98, 98)
    (saved,) = n.project_answers(model, [answer], versions=VERSIONS)["answers"]
    assert n.unfold_case(saved, 0, 1)["delay_within"] == [
        {"key": None, "within": [96, 97], "delivered": 98, "offered": 98}
    ]
    assert saved["violations"] == (
        [
            {
                "case": 1,
                "study": "cut",
                "state": [],
                "bound": "max_delay",
                "value": ["1/98", "1/49"],
                "limit": "1/100",
            }
        ]
        if expected_violations
        else []
    )
    saved_file = tmp_path / "decidable.answers.json"
    main(
        [
            "run",
            str(tmp_path / "decidable.yaml"),
            "-r",
            str(saved_file),
            "--quiet",
            "--workers",
            "1",
        ]
    )
    (reopened,) = n.read_answers(saved_file)["answers"]
    assert (
        n.unfold_case(reopened, 0, 1)["delay_within"]
        == n.unfold_case(saved, 0, 1)["delay_within"]
    )
    assert reopened["violations"] == saved["violations"]


@pytest.mark.parametrize("second_refusal", [False, True])
def test_bound_refusal_is_case_data_and_located_by_attach(second_refusal, tmp_path):
    limit, kind = 4, "ambiguous"
    doc = _split_after_cut_document(limit)
    doc["network"]["nodes"].update(X={}, Y={})
    doc["network"]["links"]["xy"] = {"ends": ["X", "Y"], "capacity": 10, "delay": 1}
    doc["demands"] = {
        "early": {"source": "X", "destination": "Y", "rate": 1, "priority": 0},
        "group": {
            "demands": {
                "d": {**doc["demands"]["d"], "priority": 1},
                "later": (
                    {"source": "T", "destination": "S", "rate": 3, "priority": 2}
                    if second_refusal
                    else {"source": "X", "destination": "Y", "rate": 2, "priority": 2}
                ),
            }
        },
    }
    doc["questions"]["placed"]["max_delay"] = [{"demands": "group/*", "limit": limit}]
    doc["questions"]["placed"]["delay_percentile"] = 50 if second_refusal else 70
    model, request = _ask_placement(doc, tmp_path / "stages.yaml")
    assert request.delay_bounds == (n.DemandBound(0, limit, (1, 2)),)
    result = frontend.run(request, workers=2, evidence=True)
    (raw,) = result.studies
    assert raw.delay_within[0] == ((6 if second_refusal else 5),)
    (entry,) = raw.delay_within[1]
    assert (entry.kind, entry.demand) == (kind, 1)
    assert (
        "proven group count is " + ("2 to 4" if second_refusal else "3 to 4")
        in entry.message
    )
    assert (
        "used links ['mc (C, M)' to 'C' (2 units), 'md (D, M)' to 'D' (1 units)]"
        in entry.message
    )
    assert "DirectedLink(" not in entry.message
    with pytest.raises(n.BoundRefused) as refused:
        n.attach(model, request, result)
    assert refused.value.cases == ((0, 1),)
    (issue,) = refused.value.refusals
    assert issue.rule == "engine-refused" and issue.places[0].key_path == (
        "questions",
        "placed",
    )
    assert (
        issue.message
        == f"question 'placed', state (), study 'cut', case 1, demand 'group/d': {kind}: {entry.message}"
    )

    # Preserve the measured case on the same axis, but give it no weight.
    (planned,) = request.studies
    cases = replace(
        planned.cases, chances=(F(1), F(0)), cause_weights=((((), F(1)),), ())
    )
    request = replace(request, studies=(replace(planned, cases=cases),))
    answer = n.attach(model, request, frontend.run(request, workers=1, evidence=True))
    assert answer.verdict == "held" and answer.violating == ()
    assert answer.studies[0].delay_within(1) == (entry,)
    (saved,) = n.project_answers(model, [answer], versions=VERSIONS)["answers"]
    healthy, cut = (n.unfold_case(saved, 0, index) for index in range(2))
    assert healthy["cause_weights"] == [{"causes": [], "weight": "1/1"}]
    assert cut["chance"] == 0 and cut["cause_weights"] == []
    assert cut["delay_within"] == [
        {"kind": kind, "demand": 1, "message": entry.message}
    ]
    doc["questions"]["placed"]["max_delay"] = [
        {"demands": "group/later", "limit": limit}
    ]
    _, later_request = _ask_placement(doc, tmp_path / "later.yaml")
    later_result = frontend.run(later_request, workers=1)
    (later,) = later_result.studies[0].delay_within[1]
    if second_refusal:
        # The reverse demand uses the opposite directions, with the same two
        # classes and choices in reverse order. It also refuses on its own.
        assert isinstance(later, n.DelayRefusal)
        assert (later.kind, later.demand) == (kind, 2)
    else:
        assert later == 2


def test_side_check_does_not_require_a_histogram_and_histogram_names_actual_case(
    tmp_path,
    capsys,
):
    path = tmp_path / "stages.yaml"
    model, request = _split_after_cut(8, path)
    answer = n.attach(model, request, frontend.run(request, workers=1))
    assert answer.verdict == "held"
    assert answer.studies[0].delay_within(1) == (n.DelayWithin(None, 8, 3, 3, 3),)
    with pytest.raises(n.Refused) as refused:
        frontend.run(request, outputs=HISTOGRAM, workers=2)
    (issue,) = refused.value.refusals
    assert issue.rule == "engine-refused"
    assert issue.places[0].key_path == ("questions", "placed")
    assert "study 0, case 1: demand 'd': ambiguous: node 'M'" in issue.message
    assert (
        "used links ['mc (C, M)' to 'C' (2 units), 'md (D, M)' to 'D' (1 units)]"
        in issue.message
    )
    assert "DirectedLink(" not in issue.message
    with pytest.raises(SystemExit) as cli:
        main(
            [
                "run",
                str(path),
                "--question",
                "placed",
                "--delay-distribution",
                "--no-results",
                "--workers",
                "1",
            ]
        )
    assert cli.value.code == 1
    assert capsys.readouterr() == ("", f"{refused.value}\n")


def test_histogram_only_reads_the_asked_maintenance_state(tmp_path):
    source = tmp_path / "stages.yaml"
    _split_after_cut(8, source)
    doc = yaml.safe_load(source.read_text())
    del doc["network"]["links"]["st"]
    del doc["failures"]
    question = doc["questions"]["placed"]
    del question["failures"], question["max_delay"]
    question["maintenance"] = {"drain": {"any": 1}}
    doc["domains"]["net"]["drain"] = {"hard": "exclude"}
    doc["maintenance"] = {
        "drain": {"select": {"links": "sb"}, "phases": [{"drain": "hard"}]}
    }
    model = n.build_model(doc)
    request = n.ask(model, "placed")
    result = frontend.run(request, outputs=HISTOGRAM, workers=1)
    (study,) = n.attach(model, request, result).studies
    # S-A admits two units at 1 ms. The two exits then carry one each at +2 and +5.
    assert study.output("delay_distribution", 0) == (_histogram((3, 1), (6, 1)),)
    assert result.native.outputs.delay_distribution is None


def test_no_offer_and_failed_forwarding_are_distinct():
    doc = document(
        {"ab": ("A", "B", 5, 1)}, {"d": ("A", "B", 2)}, {"routing": "shortest_paths"}
    )
    doc["network"]["links"]["ab"]["delay"] = 0
    doc["failures"] = {"cut": {"nodes": "B", "probability": 0.5}}
    doc["questions"]["placed"].update(failures="cut", max_delay=0)
    model = n.build_model(doc)
    request = n.ask(model, "placed")
    answer = n.attach(
        model, request, frontend.run(request, outputs=HISTOGRAM, workers=1)
    )
    assert answer.verdict == "held"
    (study,) = answer.studies
    assert study.delay_within(1) == (n.DelayWithin(None, 0, 0, 0, 0),)
    assert study.delay_within(1)[0].share is None
    assert study.output("delay_distribution", 1) == (_histogram(),)

    doc = yaml.safe_load(n.write_model(_crossing_tunnels(partial=True)))
    doc["rules"] = [{"links": "**", "set": {"delay": 0}}]
    doc["questions"]["fit"]["max_delay"] = 0
    model = n.build_model(doc)
    request = n.ask(model, "fit")
    result = frontend.run(request, outputs=HISTOGRAM, workers=1)
    assert result.studies[0].status == ("ok", "failed")
    # Both pinned paths share e0, whose two surviving circuits can carry only 2.
    assert result.studies[0].delay_within == ((2,), None)
    assert list(result.studies[0].case_outputs.delay_distribution) == [0]
    with pytest.raises(n.BoundRefused, match="did not settle at priority 0") as refused:
        n.attach(model, request, result)
    assert refused.value.cases == ((0, 1),)


def test_delay_without_a_bound_is_lazy_and_can_publish_only_bins():
    doc = yaml.safe_load(SUMMARY.read_text())
    for key in ("max_delay", "delay_percentile"):
        del doc["questions"][QUESTION][key]
    model = n.build_model(doc)
    request = n.ask(model, QUESTION)
    result = frontend.run(request, workers=1)
    assert prepare_request(request).network.link_delay is None
    assert result.studies[0].delay_within is None
    assert n.attach(model, request, result).verdict is None
    result = frontend.run(request, workers=1, outputs=HISTOGRAM, evidence=True)
    answer = n.attach(model, request, result)
    assert answer.verdict is None and answer.studies[0].delay_within(5) is None
    assert answer.studies[0].output("delay_distribution", 5) == (
        _histogram((F(34, 5), 40), (F(25, 2), 40)),
    )
    (saved,) = n.project_answers(model, [answer], versions=VERSIONS)["answers"]
    assert saved["result"]["time_unit"] == "ms"
    assert "delay_bounds" not in saved["result"]


def test_missing_delay_keeps_the_modules_authored_refusal_even_on_an_unused_wire():
    doc = document(
        {"ab": ("A", "B", 5, 1), "xy": ("X", "Y", 1, 1)},
        {"d": ("A", "B", 2)},
        {"routing": "shortest_paths"},
    )
    doc["network"]["links"]["ab"]["delay"] = 0
    model = n.build_model(doc)
    request = n.ask(model, "placed")
    assert n.attach(model, request, frontend.run(request, workers=1)).verdict is None
    with pytest.raises(n.Refused) as histogram:
        frontend.run(request, outputs=HISTOGRAM, workers=1)
    doc["questions"]["placed"]["max_delay"] = 0
    with pytest.raises(n.Refused) as bound:
        n.ask(n.build_model(doc), "placed")
    for exc in histogram, bound:
        assert len(exc.value.refusals) == 2
        for issue, sender in zip(exc.value.refusals, ("X", "Y"), strict=True):
            assert issue.rule == "missing-fact"
            assert (
                "xy" in issue.message
                and sender in issue.message
                and "delay" in issue.message
            )
            assert issue.places[0].key_path == ("network", "links", "xy")


@pytest.mark.parametrize("recorded", [False, True])
def test_replay_bound_and_histogram_refusals_are_located(recorded):
    doc = recorded_and_ecmp()
    for wire in doc["network"]["links"].values():
        wire["delay"] = 1
    doc["demands"]["idle"] = {"source": "S", "destination": "S", "rate": 1}
    if recorded:
        doc["results"]["installed"]["model"]["digest"] = n.view_digest(
            n.build_model(
                {k: v for k, v in doc.items() if k not in ("results", "questions")}
            )
        )
        question, reason = (
            "replayed",
            "recorded-table replay does not expose final path attribution",
        )
        bad_cases = ((0, 0), (0, 1))
    else:
        doc["questions"]["placed"].update(failures="cut")
        doc["failures"]["cut"]["effect"] = "drop"
        del doc["results"]
        del doc["questions"]["replayed"]
        question, reason = "placed", "installed forwarding replay is not covered"
        bad_cases = ((0, 1),)
    doc["questions"][question].update(
        demands="**",
        max_delay=[{"demands": name, "limit": 2} for name in ("d", "idle")],
    )
    model = n.build_model(doc)
    request = n.ask(model, question)
    result = frontend.run(request, workers=1)
    refusal = (n.DelayRefusal("not-covered", 0, reason), 0)
    assert result.studies[0].delay_within == (
        (refusal, refusal) if recorded else ((10, 0), refusal)
    )
    with pytest.raises(n.BoundRefused) as bound:
        n.attach(model, request, result)
    assert bound.value.cases == bad_cases
    assert bound.value.studies[0].delay_within(bad_cases[0][1])[1] == n.DelayWithin(
        1, 2, 0, 0, 0
    )
    with pytest.raises(n.Refused, match=reason) as histogram:
        frontend.run(request, outputs=HISTOGRAM, evidence=True, workers=1)
    assert f"study 0, case {bad_cases[0][1]}: demand 'd': not-covered:" in str(
        histogram.value
    )


def test_wcmp_does_not_publish_delay_counts_or_bins():
    path = Path(__file__).parents[1] / "cli" / "controller.yaml"
    doc = yaml.safe_load(path.read_text().replace("SCOPE", "group"))
    doc["rules"] = [{"links": "**", "set": {"delay": 1}}]
    doc["questions"]["fit"]["max_delay"] = 2
    model = n.build_model(doc)
    request = n.ask(model, "fit")
    result = frontend.run(request, workers=1)
    reason = "WCMP controller tables are not covered"
    assert (
        result.studies[0].delay_within
        == ((n.DelayRefusal("not-covered", 0, reason),),) * 2
    )
    with pytest.raises(n.BoundRefused, match=reason) as bound:
        n.attach(model, request, result)
    assert bound.value.cases == ((0, 0), (0, 1))
    with pytest.raises(
        n.Refused, match=f"study 0, case 0: demand 'd': not-covered: {reason}"
    ):
        frontend.run(request, workers=1, outputs=HISTOGRAM)


@pytest.mark.parametrize("evidence", [False, True])
@pytest.mark.parametrize("kind", ["max_flow", "max_scale"])
def test_model_histogram_requires_a_placement_question(evidence, kind):
    doc = document(
        {"ab": ("A", "B", 5, 1)}, {"d": ("A", "B", 2)}, {"routing": "shortest_paths"}
    )
    doc["questions"]["q"] = (
        {"type": kind, "source": "A", "destination": "B"}
        if kind == "max_flow"
        else {"type": kind, "demands": "d", "resolution": 0.25}
    )
    request = n.ask(n.build_model(doc), "q")
    assert frontend.run(request, workers=1, evidence=evidence).studies
    with pytest.raises(n.Refused) as refused:
        frontend.run(request, workers=1, evidence=evidence, outputs=HISTOGRAM)
    (issue,) = refused.value.refusals
    assert issue.rule == "engine-refused"
    assert (
        issue.message == "delivered path delay requires a placement question, got True"
    )
    assert issue.places[0].key_path == ("questions", "q")
