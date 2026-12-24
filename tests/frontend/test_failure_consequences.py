"""Exercise consequence shapes that depend on resolved failure records and carriers."""

from netlab_model import ask, build_model, cause_labels

from ngraph import frontend


def test_inline_causes_distinguish_the_sets_and_the_wires_they_pick() -> None:
    model = build_model(
        {
            "network": {
                "nodes": {"a": {}, "b": {}, "t": {}},
                "links": {"wire": {"ends": [["a", "b"], "t"], "capacity": 10}},
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "a", "destination": "t", "rate": 1}},
            "failures": {
                "p": {
                    "modes": [
                        {
                            "weight": 1,
                            "failures": [
                                {"nodes": "a"},
                                {"links": "wire", "any": "all"},
                                {"nodes": "a"},
                            ],
                        }
                    ],
                },
                "choose": {"nodes": "a", "any": 1},
            },
            "questions": {
                "certain": {"type": "placement", "demands": "d", "failures": "p"},
                "exact": {"type": "placement", "demands": "d", "failures": "choose"},
            },
        }
    )
    request = ask(model, "certain")
    (study,) = request.studies
    assert study.cases is not None
    assert tuple(cause_labels(model, c) for c in study.cases.causes) == (
        (),
        (
            ("p/modes/[0]/failures/[0]", "a"),
            ("p/modes/[0]/failures/[1]", "wire (a, t)"),
            ("p/modes/[0]/failures/[1]", "wire (b, t)"),
            ("p/modes/[0]/failures/[2]", "a"),
        ),
    )
    (exact,) = ask(model, "exact").studies
    assert exact.cases is not None
    assert exact.cases.chances == (0, 1)

    (placed,) = frontend.run(request).studies
    assert placed.status == ("ok", "ok")
    assert placed.excused[1, 0] > 0


def test_draw_keeps_the_earliest_trace_when_a_pick_merges_into_the_healthy_case() -> (
    None
):
    document: dict[str, object] = {
        "network": {
            "nodes": {"a": {}, "b": {}},
            "links": {"ab": {"ends": ["a", "b"], "capacity": 1}},
        },
        "domains": {
            "empty": {"failure": {}},
            "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}},
        },
        "demands": {"d": {"source": "a", "destination": "b", "rate": 1}},
        "failures": {
            "pick": {"domains": "empty"},
            "p": {
                "modes": [
                    {"weight": 1, "failures": ["pick"]},
                    {"weight": 1, "failures": []},
                ]
            },
        },
        "questions": {
            "q": {
                "type": "placement",
                "demands": "d",
                "failures": "p",
                "iterations": 2,
                "seed": 1,
            },
        },
    }
    model = build_model(document)
    (drawn,) = ask(model, "q").studies
    assert drawn.kind == "drawn"
    assert drawn.cases.chances is None
    assert drawn.cases.occurrences == (2,)
    assert [cause_labels(model, c) for c in drawn.cases.causes] == [
        (("pick", "empty"),)
    ]
    # The first keyed draw picks the empty mode. The later pick contributes
    # a cause but cannot replace that trace after merging into the base case.
    assert drawn.cases.traces == ((0, 1, ()),)


def test_draw_follows_numeric_address_order_in_a_twelve_member_pool() -> None:
    model = build_model(
        {
            "network": {
                "nodes": {"a": {}, "z": {}},
                "links": {"wire": {"count": 12, "ends": ["a", "z"], "capacity": 1}},
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "a", "destination": "z", "rate": 1}},
            "failures": {"cut": {"links": "wire", "any": 1}},
            "questions": {
                "q": {
                    "type": "placement",
                    "demands": "d",
                    "failures": "cut",
                    "iterations": 8,
                    "seed": 0,
                },
            },
        }
    )
    (study,) = ask(model, "q").studies
    cases = study.cases
    assert cases is not None
    assert cases.occurrences == (0, 2, 2, 1, 1, 1, 1)
    first, *traces = cases.traces
    assert first is None
    assert [(run, state, cause_labels(model, c)) for run, state, c in traces] == [
        (0, 0, (("cut", "wire[12]"),)),
        (1, 0, (("cut", "wire[1]"),)),
        (2, 0, (("cut", "wire[10]"),)),
        (3, 0, (("cut", "wire[8]"),)),
        (5, 0, (("cut", "wire[9]"),)),
        (6, 0, (("cut", "wire[7]"),)),
    ]
