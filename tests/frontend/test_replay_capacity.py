"""Check table placement at the quantum and requirement boundaries."""

from fractions import Fraction
from typing import Any

import numpy as np
import pytest
from netlab_model import (
    Fullest,
    Refused,
    TimeCaseResolver,
    ask,
    attach,
    build_model,
    gate_refusal_reason,
    view_digest,
)

from ngraph import Outputs, frontend
from tests.prepared import prepare_request


def _replayed(request):
    """Replay a recorded-table request with loads and attach its answer."""
    result = frontend.run(request, outputs=Outputs(loads=True))
    return attach(request.model, request, result)


@pytest.mark.parametrize(
    ("drain", "soft", "delivered"),
    [
        ("hard", "last_resort", 5),
        ("soft", "last_resort", 10),
        ("soft", {"metric": 10}, 10),
    ],
)
def test_recorded_diamond_keeps_its_split_under_drains(drain, soft, delivered):
    doc = _network(10, 10, 1)
    doc["network"] = {
        "nodes": {name: {} for name in ("s", "a", "b", "t")},
        "links": {
            "sa": {"ends": ["s", "a"], "capacity": 10},
            "sb": {"ends": ["s", "b"], "capacity": 10},
            "at": {"ends": ["a", "t"], "capacity": 10},
            "bt": {"ends": ["b", "t"], "capacity": 10},
        },
    }
    doc["domains"]["one"].update(nodes="**", drain={"hard": "exclude", "soft": soft})
    doc["maintenance"] = {
        "work": {"select": {"links": "bt"}, "phases": [{"drain": drain}]}
    }
    doc["questions"]["replay"]["maintenance"] = ["work"]
    doc["questions"]["kept"] = {
        "type": "placement",
        "demands": "traffic",
        "maintenance": ["work"],
        "forwarding": {"from": "engine"},
    }
    doc["questions"]["replay-source"] = {
        "type": "placement",
        "demands": "traffic",
        "forwarding": {"table": "installed"},
    }
    doc["questions"]["bound"] = {
        "type": "placement",
        "demands": "traffic",
        "maintenance": ["work"],
        "forwarding": {"from": "replay-source"},
    }
    doc["results"] = {
        "installed": {
            "model": {"producer": "fixture"},
            "forwarding": [
                {
                    "node": node,
                    "domain": "one",
                    "destination": "t",
                    "next_hops": [{"link": wire} for wire in wires],
                }
                for node, wires in (("s", ("sa", "sb")), ("a", ("at",)), ("b", ("bt",)))
            ]
            + [{"node": "t", "domain": "one", "destination": "t", "action": "receive"}],
        }
    }
    _seal(doc)
    model = build_model(doc)
    for question, recorded in (("kept", False), ("replay", True), ("bound", True)):
        request = ask(model, question)
        healthy, maintained = frontend.run(
            request, outputs=Outputs(loads=True), workers=1
        ).studies
        assert not request.states[healthy.state].tasks
        assert request.states[maintained.state].tasks
        assert (maintained.replay is not None) == recorded
        links = model.links.address(request.network.link_rows)
        assert healthy.delivered.tolist() == [[10]]
        assert dict(zip(links, healthy.from_a[0] + healthy.from_b[0], strict=True)) == {
            "sa": 5,
            "sb": 5,
            "at": 5,
            "bt": 5,
        }
        # A soft drain cannot change recorded next hops or weights. A hard
        # drain stops the far leg and loses its five units on that branch,
        # since the recorded router B has no other group member.
        assert maintained.delivered.tolist() == [[delivered if recorded else 10]]
        assert maintained.lost_path.tolist() == [[10 - delivered if recorded else 0]]
        assert maintained.excused.tolist() == [[0]]
        assert dict(
            zip(links, maintained.from_a[0] + maintained.from_b[0], strict=True)
        ) == (
            {"sa": 5, "sb": 5, "at": 5, "bt": delivered - 5}
            if recorded
            else {"sa": 10, "sb": 0, "at": 10, "bt": 0}
        )


@pytest.mark.parametrize("admission", ["controlled", "none"])
def test_recorded_domain_handoff_and_replay_through_drop(admission):
    doc = _network(10, 8, 1)
    doc["network"] = {
        "nodes": {k: {} for k in ("s", "b", "t")},
        "links": {
            "sb": {"ends": ["s", "b"], "capacity": 10},
            "p": {"ends": ["b", "t"], "capacity": 6},
            "qlink": {"ends": ["b", "t"], "capacity": 4},
        },
    }
    doc["domains"] = {
        "amber": {
            "nodes": ["s", "b"],
            "links": ["sb"],
            "forwarding": {"routing": "shortest_paths", "admission": admission},
        },
        "blue": {
            "nodes": ["b", "t"],
            "links": ["p", "qlink"],
            "forwarding": {"routing": "shortest_paths"},
        },
    }
    doc["failures"] = {"blackhole": {"links": "qlink", "effect": "drop"}}
    doc["demands"]["extra"] = dict(doc["demands"]["traffic"])
    doc["questions"].update(
        target={
            "type": "placement",
            "demands": "traffic",
            "forwarding": {"table": "installed"},
            "failures": "blackhole",
        },
        both={
            "type": "placement",
            "demands": "**",
            "forwarding": {"table": "installed"},
        },
    )
    doc["results"] = {
        "installed": {
            "model": {},
            "case": {"down": ["p"]},
            "forwarding": [
                {
                    "node": "s",
                    "domain": "amber",
                    "destination": "t",
                    "next_hops": [{"link": "sb"}],
                },
                {"node": "b", "domain": "amber", "destination": "t", "hand_to": "blue"},
                {
                    "node": "b",
                    "domain": "blue",
                    "destination": "t",
                    "next_hops": [{"link": "qlink"}],
                },
                {
                    "node": "t",
                    "domain": "blue",
                    "destination": "t",
                    "action": "receive",
                },
            ],
        }
    }
    _seal(doc)
    model = build_model(doc)
    (study,) = _replayed(ask(model, "replay")).studies
    assert study.value("offered", 0) == [8]
    assert study.value("delivered", 0) == [4]
    if admission == "controlled":
        assert [study.value(k, 0) for k in ("offered", "admitted", "unadmitted")] == [
            [8],
            [4],
            [4],
        ]
        assert study.loaded(0) == [(1, 0, 4, 4), (2, 1, 4, 10)]
        both = ask(model, "both")
        (shared,) = attach(
            model, both, frontend.run(both, outputs=Outputs(loads=True))
        ).studies
        assert shared.leaf_value("admitted", 0) == [2, 2]
        assert shared.leaf_value("unadmitted", 0) == [6, 6]
        assert shared.loaded(0) == [(1, 0, 4, 4), (2, 1, 4, 10)]
    else:
        assert study.value("lost_capacity", 0) == [4]
        assert study.loaded(0) == [(2, 1, 8, 10), (1, 0, 4, 4)]
    (target,) = _replayed(ask(model, "target")).studies
    assert target.value("delivered", 1) == [0]
    assert target.value("lost_path", 1) == ([4] if admission == "controlled" else [8])


@pytest.mark.parametrize(
    ("admission", "delivered"), [("controlled", [2, 8]), ("none", [1, 9])]
)
def test_recorded_admission_is_not_shared_delivery(admission, delivered):
    doc = _network(10, 10, 1)
    doc["network"]["nodes"]["a"] = {}
    doc["network"]["links"]["as"] = {"ends": ["a", "s"], "capacity": 2}
    doc["domains"]["one"]["nodes"] = "**"
    doc["domains"]["one"]["forwarding"]["admission"] = admission
    doc["demands"]["extra"] = {"source": "a", "destination": "t", "rate": 10}
    doc["questions"]["replay"]["demands"] = "**"
    _snapshot(doc)
    doc["results"]["installed"]["forwarding"].append(
        {
            "node": "a",
            "domain": "one",
            "destination": "t",
            "next_hops": [{"link": "as"}],
        }
    )
    _seal(doc)
    model = build_model(doc)
    request = ask(model, "replay")
    answer = attach(model, request, frontend.run(request, outputs=Outputs(loads=True)))
    (study,) = answer.studies
    assert study.leaf_value("delivered", 0) == delivered
    if admission == "none":
        assert study.leaf_value("lost_capacity", 0) == [9, 1]
    else:
        assert study.leaf_value("unadmitted", 0) == [8, 2]


@pytest.mark.parametrize(("repair", "expected"), [(False, 3), (True, 4)])
def test_recorded_weighted_group_repair(repair, expected):
    doc = _network(10, 4, 1)
    doc["network"]["nodes"]["s"]["local_repair"] = repair
    doc["network"]["links"]["other"] = {"ends": ["s", "t"], "capacity": 10}
    doc["failures"] = {"cut": {"links": "st"}}
    doc["questions"]["replay"]["failures"] = "cut"
    _snapshot(doc)
    doc["results"]["installed"]["forwarding"][0]["next_hops"] = [
        {"link": "st", "weight": 1},
        {"link": "other", "weight": 3},
    ]
    _seal(doc)
    model = build_model(doc)
    (study,) = _replayed(ask(model, "replay")).studies
    assert study.value("admitted", 1) == [4]
    assert study.value("delivered", 1) == [expected]
    assert study.value("lost_path", 1) == [4 - expected]


def test_integer_split_constrains_recorded_admission_jointly():
    doc = _network(10, 4, 1)
    doc["network"]["links"]["tight"] = {"ends": ["s", "t"], "capacity": 2}
    doc["demands"]["extra"] = dict(doc["demands"]["traffic"])
    doc["questions"]["replay"]["demands"] = "**"
    _snapshot(doc)
    doc["results"]["installed"]["forwarding"][0]["next_hops"].append({"link": "tight"})
    _seal(doc)
    model = build_model(doc)
    request = ask(model, "replay")
    result = frontend.run(request, outputs=Outputs(loads=True))
    (study,) = attach(model, request, result).studies
    assert study.leaf_value("admitted", 0) == [3, 3]
    assert study.leaf_value("unadmitted", 0) == [1, 1]
    assert result.studies[0].from_a.tolist() == [[4, 2]]


def test_joint_recorded_cycle_refuses_without_publishing_a_partial_answer():
    doc = _network(4, 4, 1)
    doc["network"] = {
        "nodes": {node: {} for node in "abcdef"},
        "links": {
            "x": {"ends": ["a", "b"], "capacity": 4},
            "y": {"ends": ["c", "d"], "capacity": 4},
            "bc": {"ends": ["b", "c"], "capacity": 10},
            "da": {"ends": ["d", "a"], "capacity": 10},
            "safe": {"ends": ["e", "f"], "capacity": 10},
        },
    }
    doc["domains"]["one"] = {
        "nodes": "**",
        "forwarding": {"routing": "shortest_paths", "admission": "none"},
    }
    doc["demands"] = {
        "early": {"source": "a", "destination": "d", "rate": 4},
        "later": {"source": "c", "destination": "b", "rate": 4},
        "unrelated": {"source": "e", "destination": "f", "rate": 1},
    }
    doc["questions"] = {
        "replay": {
            "type": "placement",
            "demands": "**",
            "forwarding": {"table": "installed"},
        }
    }
    rows = [
        {
            "node": node,
            "domain": "one",
            "destination": target,
            "next_hops": [{"link": wire}],
        }
        for node, target, wire in [
            ("a", "d", "x"),
            ("b", "d", "bc"),
            ("c", "d", "y"),
            ("c", "b", "y"),
            ("d", "b", "da"),
            ("a", "b", "x"),
            ("e", "f", "safe"),
        ]
    ]
    rows.extend(
        {"node": target, "domain": "one", "destination": target, "action": "receive"}
        for target in "bdf"
    )
    doc["results"] = {"installed": {"model": {}, "forwarding": rows}}
    _seal(doc)
    model = build_model(doc)
    request = ask(model, "replay")
    # In row order: x/y carries (4,0)/(0,4), then (2,2)/(2,2),
    # then (3,1)/(1,3) and (2,2)/(2,2) again.
    with pytest.raises(Refused) as caught:
        frontend.run(request, outputs=Outputs(loads=True))
    (issue,) = caught.value.refusals
    assert issue.rule == "engine-refused"
    assert issue.message == (
        "question 'replay', study 0, case 0: "
        "Table installed, priority 0: link sharing does not settle (period two) "
        "for rows early[0], later[0] on x (a, b) from a, y (c, d) from c"
    )
    assert issue.elements == (
        "installed",
        "priority 0",
        "early[0]",
        "later[0]",
        "x (a, b) from a",
        "y (c, d) from c",
    )
    assert issue.places[0].key_path == ("questions", "replay", "forwarding", "table")
    doc["demands"]["later"]["rate"] = 0
    _seal(doc)
    model = build_model(doc)
    (study,) = _replayed(ask(model, "replay")).studies
    assert study.value("delivered", 0) == [4, 0, 1]


def _unsettled():
    # A time run records its capture with offers. These offers meet the period-two
    # cycle above: x and y alternate (4,0)/(0,4) and (2,2)/(2,2) without settling.
    doc = _fixture(
        {
            "x": ("a", "b", 4),
            "y": ("c", "d", 4),
            "bc": ("b", "c", 10),
            "da": ("d", "a", 10),
        },
        {"early": ("a", "d", 4), "later": ("c", "b", 4)},
        [
            _row("a", "d", "x"),
            _row("b", "d", "bc"),
            _row("c", "d", "y"),
            _row("c", "b", "y"),
            _row("d", "b", "da"),
            _row("a", "b", "x"),
            _row("b", "b"),
            _row("d", "d"),
        ],
    )
    doc["results"]["installed"]["offers"] = {
        "q": 1,
        "rows": [
            {"demand": "early", "expansion": 0, "sources": [{"node": "a", "units": 4}]},
            {"demand": "later", "expansion": 0, "sources": [{"node": "c", "units": 4}]},
        ],
    }
    return doc


_UNSETTLED = (
    "link sharing does not settle (period two) "
    "for rows early[0], later[0] on x (a, b) from a, y (c, d) from c"
)


def test_recorded_target_refusal_names_the_cut():
    doc = _unsettled()
    doc["physical"] = {
        "p": {},
        "r": {},
        "cut": {"ends": ["p", "r"]},
        "spare": {"ends": ["p", "r"]},
    }
    for node in ("a", "c"):
        doc["network"]["nodes"][node]["location"] = "p"
    for node in ("b", "d"):
        doc["network"]["nodes"][node]["location"] = "r"
    for wire in ("x", "y"):
        doc["network"]["links"][wire].update(capacity=8, via={"cut": 1, "spare": 1})
    doc["failures"] = {"outage": {"physical": "cut"}}
    doc["questions"]["replay"]["failures"] = "outage"
    _seal(doc)
    request = ask(build_model(doc), "replay")
    with pytest.raises(Refused) as caught:
        frontend.run(request)
    (issue,) = caught.value.refusals
    assert issue.rule == "engine-refused" and _UNSETTLED in issue.message
    assert issue.message.startswith(
        "question 'replay', study 0, case 1 (down 'cut' in failure 'outage'): "
    )
    assert issue.places[0].key_path == ("questions", "replay", "forwarding", "table")


def test_recorded_offers_that_do_not_settle_are_refused_at_the_capture():
    request = ask(build_model(_unsettled()), "replay")
    with pytest.raises(Refused) as caught:
        frontend.run(request, outputs=Outputs(loads=True))
    (issue,) = caught.value.refusals
    assert issue.rule == "engine-refused"
    assert issue.message == (
        f"question 'replay', study 0, case 0: Table installed, priority 0: {_UNSETTLED}"
    )
    assert [place.key_path for place in issue.places] == [
        ("questions", "replay", "forwarding", "table"),
        ("results", "installed", "offers"),
    ]


@pytest.mark.parametrize("table", ["installed", "installed[2]"])
def test_a_gate_records_why_its_recorded_table_gave_no_verdict(table):
    # A maintenance gate asks the replay on a time run's state, and NetGraph
    # refuses the capture's sharing. The refusal reads as a refusal of `ask`.
    doc = _unsettled()
    doc["units"].update(rate="Gb/s", time="s")
    for node in doc["network"]["nodes"].values():
        node["detection_time"] = 0
    doc["domains"]["one"]["forwarding"]["admission"] = "none"
    doc["questions"]["replay"].update(max_loss=0, forwarding={"table": table})
    doc["questions"]["q"] = {"type": "loss_over_time", "demands": "**", "horizon": 1}
    if table != "installed":
        # A counted declaration states two tables; the evidence names the one read.
        doc["results"]["installed"]["count"] = 2
    _seal(doc)
    model = build_model(doc)
    base = TimeCaseResolver(model).resolve(())
    with pytest.raises(Refused) as based:
        frontend.run(ask(model, "replay", base=base))
    assert gate_refusal_reason("replay", based.value) == {
        "kind": "gate_refused",
        "question": "replay",
        "message": f"question 'replay', study 0, case 0: Table {table}, priority 0: {_UNSETTLED}",
        "places": [
            ["questions", "replay", "forwarding", "table"],
            ["results", table, "offers"],
        ],
    }
    with pytest.raises(ValueError, match="the refusal belongs to 'replay', not 'q'"):
        gate_refusal_reason("q", based.value)
    with pytest.raises(Refused) as unbased:
        frontend.run(ask(model, "replay"))
    with pytest.raises(ValueError, match="ask gate question 'replay' .* with base="):
        gate_refusal_reason("replay", unbased.value)


def _fast_link(capacity):
    # One kb/s demand at q = 2^-32 kb/s: a capacity at or above 2^30 kb/s is
    # 2^62 units or more, past the engine's unit range.
    doc = {
        "units": {"resolution": 2.0**-32, "rate": "kb/s"},
        "network": {
            "nodes": {"s": {}, "t": {}},
            "links": {"st": {"ends": ["s", "t"], "capacity": capacity}},
        },
        "domains": {
            "net": {
                "nodes": "**",
                "forwarding": {"routing": "shortest_paths", "admission": "none"},
            }
        },
        "demands": {"traffic": {"source": "s", "destination": "t", "rate": 1}},
        "questions": {
            "gate": {
                "type": "placement",
                "demands": "**",
                "forwarding": {"table": "saved"},
                "max_loss": 0,
            }
        },
        "results": {
            "saved": {
                "model": {},
                "forwarding": [
                    {
                        "node": "s",
                        "domain": "net",
                        "destination": "t",
                        "next_hops": [{"link": "st"}],
                    },
                    {
                        "node": "t",
                        "domain": "net",
                        "destination": "t",
                        "action": "receive",
                    },
                ],
            }
        },
    }
    _seal(doc)
    model = build_model(doc)
    return ask(model, "gate", base=TimeCaseResolver(model).resolve(()))


def test_a_gate_records_a_recorded_table_refused_while_preparing_the_network():
    # 10^8 kb/s is 2^32 * 10^8 < 2^62 units; 1.2 * 10^9 kb/s is above 2^62.
    (study,) = frontend.run(_fast_link(100_000_000)).studies
    assert study.delivered.tolist() == [[2**32]]
    with pytest.raises(Refused) as based:
        frontend.run(_fast_link(1_200_000_000))
    assert gate_refusal_reason("gate", based.value) == {
        "kind": "gate_refused",
        "question": "gate",
        "message": "the amount is at or above the bound of the units "
        "domain (2^62 units), got 1200000000",
        "places": [["network", "links", "st", "capacity"]],
    }


@pytest.mark.parametrize("capacity", [9, 10])
def test_a_gate_reports_a_circuit_cut_in_its_target_base(capacity):
    doc = _circuit_network(1)
    doc["units"].update(rate="Gb/s", time="s")
    for node in doc["network"]["nodes"].values():
        node["detection_time"] = 0
    doc["domains"]["one"]["forwarding"]["admission"] = "none"
    doc["network"]["links"]["st"].update(capacity=capacity, via={"cut": 9, "spare": 1})
    del doc["questions"]["replay"]["failures"]
    doc["questions"]["timed"] = {
        "type": "loss_over_time",
        "demands": "traffic",
        "horizon": 1,
        "failures": "outage",
    }
    _seal(doc)
    model = build_model(doc)
    resolver = TimeCaseResolver(model)
    healthy = ask(model, "replay", base=resolver.resolve(()))
    result = frontend.run(healthy, workers=1)
    assert result.studies[0].fullest == (_witness(model, "st", "s", 1, capacity),)
    (initial,) = (
        run.initial
        for study in ask(model, "timed").studies
        for run in study.time_runs
        if run.initial.causes
    )
    base = resolver.resolve((initial,))
    request = ask(model, "replay", base=base)
    (item,) = request.replays[0]
    assert item.table.capture.down.circuits == ()
    assert item.target.case.circuits == base.failures.circuits != ()
    assert request.studies[0].cases.causes == ((),)

    if capacity == 10:
        result = frontend.run(request, workers=1)
        assert result.q == 1
        assert result.studies[0].fullest == (_witness(model, "st", "s", 1, 1),)
        answer = attach(model, request, result)
        assert (answer.verdict, answer.violating) == ("held", ())
    else:
        with pytest.raises(Refused) as refused:
            frontend.run(request, workers=1)
        (issue,) = refused.value.refusals
        message = (
            "question 'replay', study 0, case 0 (down 'cut' in failure 'outage'): "
            "the circuit cut leaves 0.9 on 'st' (1 of 10 circuits of 9), "
            "below one unit of the quantum 1 (units.resolution); "
            "write resolution: 0.5 (1/2) or finer, or use auto; "
            "at resolution 0.5 this capacity reads as 0.5"
        )
        path = ("network", "links", "st", "capacity")
        gate = gate_refusal_reason("replay", refused.value)
        assert (
            issue.rule,
            issue.message,
            tuple(p.key_path for p in issue.places),
            gate,
        ) == (
            "engine-refused",
            message,
            (path,),
            {
                "kind": "gate_refused",
                "question": "replay",
                "message": message,
                "places": [list(path)],
            },
        )


@pytest.mark.parametrize("admission", ["none", "controlled"])
@pytest.mark.parametrize(
    ("priorities", "capacity", "shares"),
    [
        # Across priorities gold takes its 4 first and silver gets the rest.
        ((0, 1), 6, [4, 2]),
        ((0, 1), 7, [4, 3]),
        # Within one priority the units go in turns from the earlier address:
        # six give 3 and 3, and a seventh goes to gold.
        ((0, 0), 6, [3, 3]),
        ((0, 0), 7, [4, 3]),
    ],
)
def test_one_link_shares_by_priority_then_by_turns(
    admission, priorities, capacity, shares
):
    doc = _network(capacity, 4, 1)
    doc["domains"]["one"]["forwarding"]["admission"] = admission
    doc["demands"] = {
        name: {"source": "s", "destination": "t", "rate": 4, "priority": priority}
        for name, priority in zip(("gold", "silver"), priorities, strict=True)
    }
    doc["questions"].pop("engine")
    doc["questions"]["replay"]["demands"] = "**"
    _snapshot(doc)
    _seal(doc)
    (study,) = _replayed(ask(build_model(doc), "replay")).studies
    short = [4 - share for share in shares]
    assert study.leaf_value("delivered", 0) == shares
    if admission == "none":
        assert study.leaf_value("lost_capacity", 0) == short
    else:
        assert study.leaf_value("admitted", 0) == shares
        assert study.leaf_value("unadmitted", 0) == short


def _circuit_network(ask):
    doc = _network(9, ask, 1)
    doc["network"]["nodes"] = {"s": {"location": "p"}, "t": {"location": "q"}}
    doc["network"]["links"]["st"]["via"] = {"cut": 1, "spare": 2}
    doc["physical"] = {
        "p": {},
        "q": {},
        "cut": {"ends": ["p", "q"]},
        "spare": {"ends": ["p", "q"]},
    }
    doc["failures"] = {"outage": {"physical": "cut"}}
    doc["questions"]["replay"].update(
        demands="**", failures="outage", max_utilization=1
    )
    _snapshot(doc)
    return doc


def test_fair_capture_and_kept_circuit_loss(monkeypatch):
    from netlab_model import case_capacities

    from ngraph.frontend import _table_replay

    doc = _circuit_network(10)
    doc["demands"]["a"] = dict(doc["demands"]["traffic"])
    _seal(doc)
    model = build_model(doc)
    request = ask(model, "replay")
    reductions = []

    def effective(model, network, circuits):
        capacities = case_capacities(model, network, circuits)
        if circuits:
            reductions.append(capacities)
        return capacities

    monkeypatch.setattr(_table_replay, "case_capacities", effective)
    result = frontend.run(request, outputs=Outputs(loads=True))
    (wire,) = model.links.rows(["st"])
    assert reductions == [{int(wire): (6, 6)}]
    (study,) = attach(model, request, result).studies
    for kind, expected in {
        "offered": ([10, 10], [10, 10]),
        "admitted": ([5, 4], [5, 4]),
        "unadmitted": ([5, 6], [5, 6]),
        "delivered": ([5, 4], [3, 3]),
        "lost_capacity": ([0, 0], [2, 1]),
        "lost_path": ([0, 0], [0, 0]),
    }.items():
        assert tuple(study.leaf_value(kind, i) for i in range(2)) == expected
    assert result.studies[0].from_a.tolist() == [[9], [6]]
    assert result.studies[0].from_b.tolist() == [[0], [0]]
    assert result.studies[0].scope_from_a.tolist() == [[[9]], [[6]]]
    assert tuple((p.load, p.capacity) for p in result.studies[0].fullest) == (
        (9, 9),
        (6, 6),
    )


def test_priorities_carry_capacity_between_groups_on_capture_and_target():
    doc = _circuit_network(8)
    high = doc["demands"].pop("traffic")
    doc["demands"] = {"hi": dict(high, priority=0), "lo": dict(high, priority=1)}
    doc["questions"].pop("engine")
    _seal(doc)
    request = ask(build_model(doc), "replay")
    result = frontend.run(request, outputs=Outputs(loads=True))
    (study,) = attach(request.model, request, result).studies
    for name, healthy, cut in (
        ("admitted", [8, 1], [8, 1]),
        ("unadmitted", [0, 7], [0, 7]),
        ("delivered", [8, 1], [6, 0]),
        ("lost_capacity", [0, 0], [2, 1]),
    ):
        assert [study.leaf_value(name, i) for i in range(2)] == [healthy, cut]
    assert result.studies[0].from_a.tolist() == [[9], [6]]


@pytest.mark.parametrize("reverse", [False, True])
def test_recorded_zero_offer_stays_on_its_row(reverse):
    doc = _network(10, 5, 1)
    doc["demands"]["a"] = dict(doc["demands"]["traffic"])
    doc["questions"]["replay"]["demands"] = "**"
    _snapshot(doc)
    doc["results"]["installed"]["offers"] = {
        "q": 1,
        "rows": [
            {
                "demand": demand,
                "expansion": 0,
                "sources": [{"node": "s", "units": units}],
            }
            for demand, units in (("a", 0), ("traffic", 5))
        ],
    }
    if reverse:
        doc["results"]["installed"]["offers"]["rows"].reverse()
    _seal(doc)
    request = ask(build_model(doc), "replay")
    result = frontend.run(request, outputs=Outputs(loads=True))
    (study,) = attach(request.model, request, result).studies
    assert study.leaf_value("offered", 0) == [0, 5]
    assert study.leaf_value("delivered", 0) == [0, 5]
    assert study.leaf_value("dropped", 0) == [0, 0]
    assert result.studies[0].from_a.tolist() == [[5]]


def _row(source, destination, link=None):
    row = {"node": source, "domain": "one", "destination": destination}
    return (
        dict(row, action="receive")
        if link is None
        else dict(row, next_hops=[{"link": link}])
    )


def _fixture(links, demands, rows):
    doc = _network(1, 1, 1)
    doc["network"] = {
        "nodes": {n: {} for a, b, _ in links.values() for n in (a, b)},
        "links": {
            name: {"ends": [a, b], "capacity": cap}
            for name, (a, b, cap) in links.items()
        },
    }
    doc["domains"]["one"]["nodes"] = "**"
    doc["demands"] = {
        name: {"source": a, "destination": b, "rate": rate}
        for name, (a, b, rate) in demands.items()
    }
    doc["questions"].pop("engine")
    doc["questions"]["replay"]["demands"] = "**"
    doc["results"] = {"installed": {"model": {}, "forwarding": rows}}
    _seal(doc)
    return doc


def test_address_tie_with_a_bystander():
    doc = _fixture(
        {
            "ah": ("a", "h", 100),
            "bh": ("b", "h", 100),
            "ht": ("h", "t", 9),
            "cu": ("c", "u", 100),
        },
        {"b": ("b", "t", 10), "a": ("a", "t", 10), "c": ("c", "u", 10)},
        [
            _row("a", "t", "ah"),
            _row("b", "t", "bh"),
            _row("h", "t", "ht"),
            _row("t", "t"),
            _row("c", "u", "cu"),
            _row("u", "u"),
        ],
    )
    request = ask(build_model(doc), "replay")
    (study,) = attach(
        request.model, request, frontend.run(request, outputs=Outputs(loads=True))
    ).studies
    assert study.leaf_value("admitted", 0) == [5, 4, 10]
    assert study.leaf_value("delivered", 0) == [5, 4, 10]


def test_source_failure_excuses_its_own_row():
    doc = _fixture(
        {"st": ("s", "t", 10), "xt": ("x", "t", 10)},
        {"s": ("s", "t", 4), "x": ("x", "t", 4)},
        [_row("s", "t", "st"), _row("x", "t", "xt"), _row("t", "t")],
    )
    doc["failures"] = {"xdown": {"nodes": "x"}}
    doc["questions"]["replay"]["failures"] = "xdown"
    _seal(doc)
    request = ask(build_model(doc), "replay")
    (study,) = _replayed(request).studies
    assert study.leaf_value("delivered", 0) == [4, 4]
    assert study.leaf_value("delivered", 1) == [4, 0]
    assert study.leaf_value("offered", 1) == [4, 0]
    assert study.leaf_value("excused", 1) == [0, 4]
    assert study.leaf_value("lost_capacity", 1) == [0, 0]
    assert study.leaf_value("lost_path", 1) == [0, 0]


def _overlapping_links():
    doc = _fixture(
        {"ab": ("a", "b", 9), "bc": ("b", "c", 9)},
        {"a": ("a", "b", 10), "b": ("a", "c", 10), "c": ("b", "c", 10)},
        [
            _row("a", "b", "ab"),
            _row("b", "b"),
            _row("a", "c", "ab"),
            _row("b", "c", "bc"),
            _row("c", "c"),
        ],
    )
    doc["failures"] = {"cut": {"links": "ab"}}
    doc["questions"]["replay"]["failures"] = "cut"
    _seal(doc)
    return doc


def test_capture_keeps_its_admission_in_both_targets():
    request = ask(build_model(_overlapping_links()), "replay")
    (study,) = attach(
        request.model, request, frontend.run(request, outputs=Outputs(loads=True))
    ).studies
    for case in range(2):
        assert study.leaf_value("admitted", case) == [5, 4, 5]
    assert study.leaf_value("delivered", 0) == [5, 4, 5]
    assert study.leaf_value("delivered", 1) == [0, 0, 5]


@pytest.mark.timeout(5)
def test_admission_finishes_on_five_site_ring():
    nodes = tuple("abcde")
    links = {f"l{i}": (node, nodes[(i + 1) % 5], 29) for i, node in enumerate(nodes)}
    demands = {f"{a}{b}": (a, b, 10) for a in nodes for b in nodes if a != b}
    rows = [
        _row(a, b, None if a == b else f"l{i if (j - i) % 5 <= 2 else (i - 1) % 5}")
        for i, a in enumerate(nodes)
        for j, b in enumerate(nodes)
    ]
    request = ask(build_model(_fixture(links, demands, rows)), "replay")
    (study,) = frontend.run(request, outputs=Outputs(loads=True)).studies
    assert study.leaf_amounts["admitted"].tolist() == study.delivered.tolist()
    assert 9 <= min(study.delivered[0]) <= max(study.delivered[0]) <= 10
    assert np.all(study.from_a <= 29) and np.all(study.from_b <= 29)


@pytest.mark.timeout(5)
def test_admission_finishes_on_fourteen_tied_rows():
    doc = _fixture(
        {"xt": ("x", "t", 66), "yt": ("y", "t", 66)},
        {f"{node}{i}": (node, "t", 10) for node in "xy" for i in range(7)},
        [_row("x", "t", "xt"), _row("y", "t", "yt"), _row("t", "t")],
    )
    request = ask(build_model(doc), "replay")
    (study,) = frontend.run(request, outputs=Outputs(loads=True)).studies
    assert study.delivered.tolist() == [([10] * 3 + [9] * 4) * 2]
    assert study.from_b.tolist() == [[66, 66]]


def _network(capacity: float, rate: float, resolution: str | int) -> dict[str, Any]:
    return {
        "units": {"resolution": resolution},
        "network": {
            "nodes": {"s": {}, "t": {}},
            "links": {"st": {"ends": ["s", "t"], "capacity": capacity}},
        },
        "domains": {
            "one": {"nodes": ["s", "t"], "forwarding": {"routing": "shortest_paths"}}
        },
        "demands": {"traffic": {"source": "s", "destination": "t", "rate": rate}},
        "questions": {
            "engine": {"type": "placement", "demands": "traffic"},
            "replay": {
                "type": "placement",
                "demands": "traffic",
                "forwarding": {"table": "installed"},
            },
        },
    }


def _snapshot(
    document: dict[str, Any], name: str = "installed", failed: tuple[str, ...] = ()
) -> None:
    record = {
        "model": {"producer": "fixture"},
        "forwarding": [
            {
                "node": "s",
                "domain": "one",
                "destination": "t",
                "next_hops": [{"link": "st"}],
            },
            {"node": "t", "domain": "one", "destination": "t", "action": "receive"},
        ],
    }
    if failed:
        record["case"] = {"down": list(failed)}
    document.setdefault("results", {})[name] = record


def _seal(document: dict[str, Any]) -> None:
    base = {
        key: value
        for key, value in document.items()
        if key not in {"results", "questions"}
    }
    digest = view_digest(build_model(base))
    for record in document["results"].values():
        record["model"]["digest"] = digest


def _witness(model, link, sender, load, capacity, ties=0):
    (wire,) = model.links.rows((link,))
    (node,) = model.nodes.rows((sender,))
    return Fullest((int(wire), int(node)), load, capacity, ties)


@pytest.mark.parametrize(
    ("rate", "action", "sender", "load", "limit", "verdict"),
    [
        (0, "route", "s", 0, 0, "held"),
        (0, "drop", "s", 0, 0, "held"),
        (2, "drop", "s", 0, 0, "held"),
        (2, "route", "t", 2, 0, "violated"),
        (2, "route", "t", 2, 0.25, "held"),
    ],
)
def test_recorded_fullest_compares_both_directions(
    rate, action, sender, load, limit, verdict
):
    doc = _network(8, rate, 1)
    doc["demands"]["traffic"].update(source="t", destination="s")
    doc["questions"]["replay"]["max_utilization"] = limit
    _snapshot(doc)
    first = (
        _row("t", "s", "st")
        if action == "route"
        else {"node": "t", "domain": "one", "destination": "s", "action": "drop"}
    )
    doc["results"]["installed"]["forwarding"] = [first, _row("s", "s")]
    _seal(doc)
    model = build_model(doc)
    request = ask(model, "replay")
    for options in ({}, {"outputs": Outputs(loads=True)}):
        result = frontend.run(request, workers=1, **options)
        # Without a load both directions are equally empty.
        expected = _witness(model, "st", sender, load, 8, 0 if load else 1)
        assert result.q == 1
        assert result.studies[0].fullest == (expected,)
        answer = attach(model, request, result)
        assert answer.studies[0].value("delivered", 0) == [load]
        assert answer.verdict == verdict
        assert [
            (v.case, v.bound, v.edge, v.value, v.limit) for v in answer.violating
        ] == (
            [(0, "max_utilization", expected.edge, Fraction(1, 4), 0)]
            if verdict == "violated"
            else []
        )


@pytest.mark.parametrize(("capacity", "bounded"), [(8, True), (0, True), (8, False)])
def test_recorded_fullest_with_no_walks(capacity, bounded):
    doc = _network(capacity, 2, 1)
    doc["demands"]["traffic"]["destination"] = "s"
    if bounded:
        doc["questions"]["replay"]["max_utilization"] = 0
    _snapshot(doc)
    _seal(doc)
    model = build_model(doc)
    request = ask(model, "replay")
    assert request.replays[0][0].target.walks == ()
    result = frontend.run(request, workers=1)
    expected = _witness(model, "st", "s", 0, 8, 1) if capacity else None
    assert result.studies[0].fullest == (expected,)
    answer = attach(model, request, result)
    assert (answer.verdict, answer.violating) == ("held" if bounded else None, ())


def test_recorded_zero_witness_uses_typed_link_and_sender_order():
    doc = _network(25, 0, 1)
    doc["network"]["nodes"]["u"] = {"count": 10}
    doc["network"]["links"]["hop"] = {
        "count": 10,
        "ends": ["u[10]", "u[2]"],
        "capacity": 7,
    }
    doc["failures"] = {"first": {"links": "hop[1]"}}
    doc["questions"]["replay"].update(failures="first", max_utilization=0)
    _snapshot(doc)
    _seal(doc)
    model = build_model(doc)
    request = ask(model, "replay")
    result = frontend.run(request, workers=1)
    assert result.studies[0].fullest == (
        _witness(model, "hop[1]", "u[2]", 0, 7, 21),
        _witness(model, "hop[2]", "u[2]", 0, 7, 19),
    )
    answer = attach(model, request, result)
    assert (answer.verdict, answer.violating) == ("held", ())


def test_recorded_zero_witness_orders_the_wires_of_one_member():
    doc = _network(8, 0, 1)
    doc["network"]["nodes"].update(x={"count": 2}, y={"count": 2})
    doc["network"]["links"]["fan"] = {
        "ends": ["x", "y"],
        "capacity": {"x[1]": 0, "x[2]": 7, "y": 19},
    }
    doc["failures"] = {"outage": {"nodes": "x[2]"}}
    doc["questions"]["replay"].update(failures="outage", max_utilization=0)
    _snapshot(doc)
    _seal(doc)
    model = build_model(doc)
    request = ask(model, "replay")
    result = frontend.run(request, workers=1)
    first, second = model.links.link_rows(
        (("fan", "x[2]", "y[1]"), ("fan", "x[1]", "y[1]"))
    )
    x2, y1 = model.nodes.rows(("x[2]", "y[1]"))
    assert result.studies[0].fullest == (
        Fullest((int(first), int(x2)), 0, 7, 7),
        Fullest((int(second), int(y1)), 0, 19, 3),
    )
    answer = attach(model, request, result)
    assert (answer.verdict, answer.violating) == ("held", ())


@pytest.mark.parametrize(
    ("first_extra", "link", "sender", "ties"),
    [(1, "zz", "m", 0), (0, "aa", "s", 1)],
    ids=["distinct-exact-ratios", "equal-ratios"],
)
def test_recorded_fullest_compares_positive_ratios_exactly(
    first_extra, link, sender, ties
):
    capacity = 2**55
    doc = _fixture(
        {"aa": ("s", "m", capacity + first_extra), "zz": ("m", "t", capacity)},
        {"traffic": ("s", "t", 3)},
        [_row("s", "t", "aa"), _row("m", "t", "zz"), _row("t", "t")],
    )
    doc["questions"]["replay"]["max_utilization"] = 0
    model = build_model(doc)
    request = ask(model, "replay")
    result = frontend.run(request, workers=1)
    # Both hops carry three units. Equal exact ratios favor aa over zz.
    assert result.q == 1
    expected = _witness(model, link, sender, 3, capacity, ties)
    assert result.studies[0].fullest == (expected,)
    answer = attach(model, request, result)
    assert answer.verdict == "violated"
    (violation,) = answer.violating
    assert (violation.bound, violation.edge, violation.value, violation.limit) == (
        "max_utilization",
        expected.edge,
        Fraction(3, capacity),
        0,
    )


@pytest.mark.parametrize(
    ("failure", "target"),
    [
        pytest.param({"physical": "cut"}, ("st", "s", 5, 2), id="circuit"),
        pytest.param({"links": "st", "from": "s"}, ("st", "t", 10, 1), id="direction"),
        pytest.param(
            {"links": "st", "from": "s", "effect": "drop"},
            ("st", "t", 10, 1),
            id="drop-direction",
        ),
        pytest.param({"links": "st"}, ("z-spare", "y", 4, 0), id="link"),
        pytest.param(
            {"links": "st", "effect": "drop"}, ("z-spare", "y", 4, 0), id="drop-link"
        ),
        pytest.param({"nodes": "s"}, ("z-spare", "y", 4, 0), id="node"),
        pytest.param(
            {"nodes": "s", "effect": "drop"}, ("z-spare", "y", 4, 0), id="drop-node"
        ),
        pytest.param({"links": "**", "any": "all"}, None, id="all-links"),
    ],
)
def test_recorded_zero_witness_uses_target_capacities(failure, target):
    doc = _circuit_network(0)
    doc["units"]["resolution"] = 2
    doc["network"]["nodes"].update(x={}, y={})
    doc["network"]["links"]["st"]["capacity"] = {"s": 15, "t": 21}
    doc["network"]["links"]["st"]["via"] = {"cut": 1, "spare": 3}
    doc["network"]["links"]["z-spare"] = {
        "ends": ["x", "y"],
        "capacity": {"x": 0, "y": 8},
    }
    doc["failures"] = {"outage": failure}
    doc["questions"]["replay"]["max_utilization"] = 0
    doc["results"]["installed"]["forwarding"][0] = {
        "node": "s",
        "domain": "one",
        "destination": "t",
        "action": "drop",
    }
    _seal(doc)
    model = build_model(doc)
    request = ask(model, "replay")
    result = frontend.run(request, workers=1)
    expected = None
    if target is not None:
        link, sender, capacity, ties = target
        expected = _witness(model, link, sender, 0, capacity, ties)
    assert result.q == 2
    assert result.studies[0].fullest == (_witness(model, "st", "s", 0, 7, 2), expected)
    answer = attach(model, request, result)
    assert (answer.verdict, answer.violating) == ("held", ())


def test_recorded_zero_witness_uses_the_target_hard_drain():
    doc = _network(8, 0, 1)
    doc["domains"]["one"]["drain"] = {"hard": "exclude"}
    doc["maintenance"] = {
        "work": {"select": {"links": "st", "from": "s"}, "phases": [{"drain": "hard"}]}
    }
    doc["questions"]["replay"].update(maintenance=["work"], max_utilization=0)
    _snapshot(doc)
    _seal(doc)
    model = build_model(doc)
    request = ask(model, "replay")
    result = frontend.run(request, workers=1)
    healthy, maintained = result.studies
    assert healthy.fullest == (_witness(model, "st", "s", 0, 8, 1),)
    assert maintained.fullest == (_witness(model, "st", "t", 0, 8),)
    answer = attach(model, request, result)
    assert (answer.verdict, answer.violating) == ("held", ())


@pytest.mark.parametrize(
    ("capacity", "rate", "resolution", "quantum", "expected"),
    [
        (0.1, 0.1, "auto", Fraction(1, 32768), Fraction(3276, 32768)),
        (2.5, 3, 1, Fraction(1), Fraction(2)),
        (0, 1, 1, Fraction(1), Fraction(0)),
        (1, 1, 1, Fraction(1), Fraction(1)),
    ],
)
def test_replay_and_engine_use_the_same_capacity_units(
    capacity: float,
    rate: float,
    resolution: str | int,
    quantum: Fraction,
    expected: Fraction,
) -> None:
    document = _network(capacity, rate, resolution)
    _snapshot(document)
    _seal(document)
    for question in document["questions"].values():
        question["max_utilization"] = 1
    model = build_model(document)
    engine = ask(model, "engine")
    replay = ask(model, "replay")
    assert prepare_request(engine).q == quantum
    native = attach(model, engine, frontend.run(engine))
    replayed = _replayed(replay)
    assert replayed.q == quantum
    assert native.studies[0].value("delivered", 0) == [expected]
    assert replayed.studies[0].value("delivered", 0) == [expected]
    assert native.verdict == replayed.verdict == "held"


def test_zero_loss_and_unit_fill_agree_on_auto_quantum() -> None:
    document = _network(0.1, 0.1, "auto")
    _snapshot(document)
    _seal(document)
    for question in document["questions"].values():
        question.update(max_utilization=1, max_loss=0)
    model = build_model(document)
    engine = ask(model, "engine")
    replay = ask(model, "replay")
    assert attach(model, engine, frontend.run(engine)).verdict == "violated"
    assert attach(model, replay, frontend.run(replay)).verdict == "violated"


def test_fill_uses_floored_capacity_at_the_result_quantum() -> None:
    document = _network(9.6, 9, 1)
    _snapshot(document)
    _seal(document)
    for question in document["questions"].values():
        question["max_utilization"] = 0.9
    model = build_model(document)
    engine = ask(model, "engine")
    replay = ask(model, "replay")
    for request, result in (
        (engine, frontend.run(engine)),
        (replay, frontend.run(replay)),
    ):
        (study,) = (answer := attach(model, request, result)).studies
        assert result.q == 1
        assert study.value("delivered", 0) == [9]
        assert answer.verdict == "violated"
        (violation,) = answer.violating
        assert (violation.value, violation.limit) == (1, Fraction(9, 10))


def test_fill_rounds_the_remaining_circuits_down_after_a_cut() -> None:
    document = _network(12, 7, 1)
    document["network"]["nodes"] = {"s": {"location": "p"}, "t": {"location": "q"}}
    document["network"]["links"]["st"] = {
        "ends": ["s", "t"],
        "capacity": 12,
        "via": {"cut": 2, "spare": 3},
    }
    document["physical"] = {
        "p": {},
        "q": {},
        "cut": {"ends": ["p", "q"]},
        "spare": {"ends": ["p", "q"]},
    }
    document["failures"] = {"outage": {"physical": "cut"}}
    document["questions"]["engine"].update(failures="outage", max_utilization=0.98)
    model = build_model(document)
    request = ask(model, "engine")
    result = frontend.run(request, outputs=Outputs(loads=True))
    answer = attach(model, request, result)
    (study,) = answer.studies
    assert result.q == 1
    assert [study.value("delivered", case) for case in (0, 1)] == [
        [7],
        [7],
    ]
    assert answer.verdict == "violated"
    (violation,) = answer.violating
    assert (violation.study, violation.case) == ("outage", 1)


@pytest.mark.parametrize(
    ("admission", "recorded"),
    [("controlled", False), ("controlled", True), ("none", False)],
)
def test_recorded_domain_walk_can_revisit_a_router_only_without_capture_admission(
    admission, recorded
):
    doc = _network(10, 4, 1)
    doc["network"] = {
        "nodes": {n: {} for n in ("s", "b", "c", "t")},
        "links": {
            name: {"ends": [a, b], "capacity": 10}
            for name, a, b in (
                ("sb", "s", "b"),
                ("bc", "b", "c"),
                ("cb", "c", "b"),
                ("bt", "b", "t"),
            )
        },
    }
    doc["domains"] = {
        "amber": {
            "nodes": ["s", "b", "c"],
            "links": ["sb", "bc"],
            "forwarding": {
                "routing": "shortest_paths",
                "admission": admission,
            },
        },
        "blue": {
            "nodes": ["c", "b", "t"],
            "links": ["cb", "bt"],
            "forwarding": {"routing": "shortest_paths"},
        },
    }
    table = {
        "model": {},
        "case": {},
        "forwarding": [
            {"node": node, "domain": domain, "destination": "t", **action}
            for node, domain, action in (
                ("s", "amber", {"next_hops": [{"link": "sb"}]}),
                ("b", "amber", {"next_hops": [{"link": "bc"}]}),
                ("c", "amber", {"hand_to": "blue"}),
                ("c", "blue", {"next_hops": [{"link": "cb"}]}),
                ("b", "blue", {"next_hops": [{"link": "bt"}]}),
                ("t", "blue", {"action": "receive"}),
            )
        ],
    }
    if recorded:
        table["offers"] = {
            "q": 1,
            "rows": [
                {
                    "demand": "traffic",
                    "expansion": 0,
                    "sources": [{"node": "s", "units": 4}],
                }
            ],
        }
    doc["results"] = {"installed": table}
    _seal(doc)
    request = ask(build_model(doc), "replay")
    if admission == "controlled" and not recorded:
        with pytest.raises(
            Refused,
            match=r"Walk traffic\[0\] follows s → b → c → b → t and revisits b in amber and blue",
        ) as error:
            frontend.run(request)
        assert error.value.refusals[0].rule == "not-implemented"
        assert (
            "Use admission: none or recorded offers." in error.value.refusals[0].message
        )
    else:
        (study,) = frontend.run(request, outputs=Outputs(loads=True)).studies
        assert study.delivered.tolist() == [[4]]
        assert (study.from_a + study.from_b).tolist() == [[4, 4, 4, 4]]


@pytest.mark.parametrize(
    ("admission", "recorded"),
    [("controlled", False), ("controlled", True), ("none", False)],
)
def test_recorded_capture_refuses_merging_distinct_contexts(admission, recorded):
    doc = _network(10, 4, 1)
    links = (
        ("sa", "s", "a", 10),
        ("sb", "s", "b", 10),
        ("ac", "a", "c", 10),
        ("cl", "c", "l", 2),
        ("lt", "l", "t", 10),
        ("bc", "b", "c", 10),
        ("cr", "c", "r", 10),
        ("rt", "r", "t", 10),
    )
    doc["network"] = {
        "nodes": {n: {} for n in "sabtclr"},
        "links": {n: {"ends": [a, b], "capacity": cap} for n, a, b, cap in links},
    }
    doc["domains"] = {
        name: {
            "nodes": list(nodes),
            "links": wires.split(),
            "forwarding": {"routing": "shortest_paths", "admission": admission},
        }
        for name, nodes, wires in (
            ("front", "sab", "sa sb"),
            ("left", "aclt", "ac cl lt"),
            ("right", "bcrt", "bc cr rt"),
        )
    }

    def hop(wire):
        return {"next_hops": [{"link": wire}]}

    doc["results"] = {
        "installed": {
            "model": {},
            "case": {},
            "forwarding": [
                {"node": node, "domain": domain, "destination": "t", **action}
                for node, domain, action in (
                    (
                        "s",
                        "front",
                        {"next_hops": [{"link": "sa", "weight": 3}, {"link": "sb"}]},
                    ),
                    ("a", "front", {"hand_to": "left"}),
                    ("b", "front", {"hand_to": "right"}),
                    ("a", "left", hop("ac")),
                    ("c", "left", hop("cl")),
                    ("l", "left", hop("lt")),
                    ("b", "right", hop("bc")),
                    ("c", "right", hop("cr")),
                    ("r", "right", hop("rt")),
                    ("t", "left", {"action": "receive"}),
                    ("t", "right", {"action": "receive"}),
                )
            ],
        }
    }
    if recorded:
        doc["results"]["installed"]["offers"] = {
            "q": 1,
            "rows": [
                {
                    "demand": "traffic",
                    "expansion": 0,
                    "sources": [{"node": "s", "units": 2}],
                }
            ],
        }
    _seal(doc)
    request = ask(build_model(doc), "replay")
    if admission == "controlled" and not recorded:
        with pytest.raises(
            Refused, match="walk traffic.*physical router 'c'.*two contexts"
        ) as error:
            frontend.run(request)
        (issue,) = error.value.refusals
        assert issue.rule == "not-implemented"
        assert "(domain 'left', destination 't')" in issue.message
        assert "(domain 'right', destination 't')" in issue.message
        assert "Use admission: none or recorded offers." in issue.message
    else:
        (study,) = frontend.run(request, outputs=Outputs(loads=True)).studies
        assert study.delivered.tolist() == [[2 if recorded else 3]]


def test_controlled_table_capture_keeps_the_first_dead_weighted_turn():
    doc = _network(10, 4, 1)
    doc["network"]["nodes"]["s"]["local_repair"] = False
    doc["network"]["links"]["tail"] = {"ends": ["s", "t"], "capacity": 10}
    _snapshot(doc)
    installed = doc["results"]["installed"]
    installed["case"] = {"down": ["st"]}
    installed["forwarding"][0]["next_hops"] = [
        {"link": "st", "weight": 1},
        {"link": "tail", "weight": 3},
    ]
    _seal(doc)
    request = ask(build_model(doc), "replay")
    (answer,) = frontend.run(request, outputs=Outputs(loads=True)).studies
    # The live path wins at 3 and 3/2. At the third unit both quotients
    # are one, and the earlier broken link wins. Removing that branch
    # in the native DAG must not allow later traffic to use the live path.
    assert answer.leaf_amounts["admitted"].tolist() == [[2]]
    assert answer.delivered.tolist() == [[2]]


def test_recorded_live_prefix_does_not_spend_the_physical_capacity_range():
    rows = [
        dict(
            node="s",
            domain="one",
            destination="t",
            next_hops=[{"link": "sa", "weight": 1}, {"link": "st", "weight": 3}],
        ),
        dict(node="a", domain="one", destination="t", action="drop"),
        _row("t", "t"),
    ]
    capacity = (1 << 62) - 2
    doc = _fixture(
        {"sa": ("s", "a", {"s": 1, "a": 0}), "st": ("s", "t", {"s": capacity, "t": 0})},
        {"d": ("s", "t", 4)},
        rows,
    )
    request = ask(build_model(doc), "replay")
    (answer,) = frontend.run(request, outputs=Outputs(loads=True)).studies
    assert answer.leaf_amounts["admitted"].tolist() == [[2]]
    assert answer.delivered.tolist() == [[2]]


def test_recorded_live_prefix_leaves_the_original_ask_in_webster_turns():
    rows = [
        dict(
            node="s",
            domain="one",
            destination="t",
            next_hops=[{"link": "sa", "weight": 1}, {"link": "st", "weight": 3}],
        ),
        dict(node="a", domain="one", destination="t", action="drop"),
        _row("t", "t"),
    ]
    doc = _fixture(
        {"sa": ("s", "a", 1), "st": ("s", "t", 2)},
        {"big": ("s", "t", 10), "small": ("s", "t", 1)},
        rows,
    )
    (answer,) = frontend.run(ask(build_model(doc), "replay")).studies
    # Big's first two keys (1/20, 3/20) beat small's first (1/2).
    # Cutting big's ask to 2 would instead give grants of 1 and 1.
    assert answer.leaf_amounts["admitted"].tolist() == [[2, 0]]
    assert answer.delivered.tolist() == [[2, 0]]


def test_recorded_live_prefix_keeps_a_branch_spent_by_an_earlier_priority():
    rows = [
        dict(
            node="s",
            domain="one",
            destination="t",
            next_hops=[{"link": "sa", "weight": 1}, {"link": "st", "weight": 3}],
        ),
        _row("s", "a", "sa"),
        _row("a", "a"),
        _row("a", "t", "at"),
        _row("t", "t"),
    ]
    doc = _fixture(
        {"sa": ("s", "a", 1), "at": ("a", "t", 10), "st": ("s", "t", 10)},
        {"senior": ("s", "a", 1), "junior": ("s", "t", 4)},
        rows,
    )
    doc["demands"]["senior"]["priority"] = 0
    doc["demands"]["junior"]["priority"] = 1
    _seal(doc)
    (answer,) = frontend.run(ask(build_model(doc), "replay")).studies
    assert answer.leaf_amounts["admitted"].tolist() == [[1, 2]]
    assert answer.delivered.tolist() == [[1, 2]]


@pytest.mark.parametrize(("recorded", "admitted"), [(False, 10), (True, 3)])
def test_fractional_replay_capture_and_target_budgets(recorded, admitted):
    doc = _network(10.5, 11, 1)
    doc["network"]["nodes"] = {"s": {"location": "p"}, "t": {"location": "q"}}
    doc["network"]["links"]["st"]["via"] = {"cut": 16, "keep": 5}
    doc["physical"] = {
        "p": {},
        "q": {},
        "cut": {"ends": ["p", "q"]},
        "keep": {"ends": ["p", "q"]},
    }
    doc["failures"] = {"outage": {"physical": "cut"}}
    _snapshot(doc)
    if recorded:
        doc["results"]["installed"]["offers"] = {
            "q": 1,
            "rows": [
                {
                    "demand": "traffic",
                    "expansion": 0,
                    "sources": [{"node": "s", "units": 3}],
                }
            ],
        }
    doc["questions"]["capture"] = doc["questions"]["replay"]
    doc["questions"]["replay"] = {
        "type": "placement",
        "demands": "traffic",
        "forwarding": {"from": "capture"},
        "failures": "outage",
        "max_utilization": 1,
    }
    _seal(doc)
    model = build_model(doc)
    request = ask(model, "replay")
    result = frontend.run(request)
    answer = attach(model, request, result)
    (study,) = answer.studies
    assert result.q == 1 and answer.verdict == "held"
    offered = admitted if recorded else 11
    assert study.value("offered", 0) == study.value("offered", 1) == [offered]
    if recorded:
        with pytest.raises(ValueError, match="no quantity 'admitted'"):
            study.value("admitted", 1)
    else:
        assert study.value("admitted", 0) == study.value("admitted", 1) == [admitted]
    assert study.value("delivered", 0) == [admitted]
    assert study.value("delivered", 1) == [2]
    assert result.studies[0].fullest[1].capacity == 2


def test_replay_keeps_one_unit_boundary_exact_after_a_circuit_cut():
    doc = _network(1.1428571428571428, 100, 1)
    doc["network"]["nodes"] = {"s": {"location": "p"}, "t": {"location": "q"}}
    doc["network"]["links"]["st"]["via"] = {"pa": 1, "pb": 7}
    doc["physical"] = {
        "p": {},
        "q": {},
        "pa": {"ends": ["p", "q"]},
        "pb": {"ends": ["p", "q"]},
    }
    doc["failures"] = {"cut": {"physical": "pa"}}
    doc["questions"]["replay"].update(failures="cut", max_utilization=1)
    _snapshot(doc)
    _seal(doc)
    model = build_model(doc)
    request = ask(model, "replay")
    # Seven circuits leave 0.99999999999999995, not binary64 1.0.
    with pytest.raises(Refused, match="below one unit") as refused:
        frontend.run(request)
    assert refused.value.refusals[0].places[0].key_path == ("failures", "cut")


@pytest.mark.parametrize("recorded_q", ["1/512", 1])
def test_capture_quantum_message_names_the_scale_answer(recorded_q):
    doc = _network(10.5, 3, "auto")
    doc["questions"]["most"] = {
        "type": "max_scale",
        "resolution": 0.01,
        "demands": "traffic",
    }
    doc["questions"]["replay"]["scale"] = "most"
    _snapshot(doc)
    doc["results"]["installed"]["offers"] = {
        "q": recorded_q,
        "rows": [
            {
                "demand": "traffic",
                "expansion": 0,
                "sources": [{"node": "s", "units": 3}],
            }
        ],
    }
    _seal(doc)
    model = build_model(doc)
    search = ask(model, "most")
    answer = attach(model, search, frontend.run(search))
    assert answer.q == Fraction(1, 512)
    if recorded_q == "1/512":
        request = ask(model, "replay", answers={"most": answer})
        assert frontend.run(request).q == answer.q
    else:
        with pytest.raises(Refused) as refused:
            ask(model, "replay", answers={"most": answer})
        (issue,) = refused.value.refusals
        assert issue.rule == "range"
        assert (
            issue.message
            == "Capture quantum 1 differs from the quantum 1/512 of scale answer 'most'"
        )
        assert issue.places[0].key_path == ("results", "installed", "offers", "q")


@pytest.mark.parametrize("when", ["target", "capture", "recorded-offers"])
def test_recorded_case_checks_the_capacity_of_an_unused_direction(when):
    doc = _circuit_network(5)
    direct = doc["network"]["links"]["st"]
    doc["network"]["links"]["unused"] = {
        **direct,
        "capacity": 10,
        "via": {"cut": 91, "spare": 9},
    }
    del direct["via"]
    if when != "target":
        del doc["questions"]["replay"]["failures"]
        doc["questions"]["capture"] = doc["questions"]["replay"]
        doc["questions"]["replay"] = {
            "type": "placement",
            "demands": "traffic",
            "forwarding": {"from": "capture"},
        }
        table = doc["results"]["installed"]
        table["case"] = {"circuits": [{"link": "unused", "carriers": {"cut": 91}}]}
        if when == "recorded-offers":
            table["offers"] = {
                "q": 1,
                "rows": [
                    {
                        "demand": "traffic",
                        "expansion": 0,
                        "sources": [{"node": "s", "units": 3}],
                    }
                ],
            }
    _seal(doc)
    request = ask(build_model(doc), "replay")
    if when != "target":
        (case,) = request.replays[0]
        assert case.table.capture.down.circuits and not case.target.case.circuits
    with pytest.raises(Refused, match="below one unit of the quantum 1") as refused:
        frontend.run(request)
    (issue,) = refused.value.refusals
    assert issue.places[0].key_path == (
        ("failures", "outage")
        if when == "target"
        else ("results", "installed", "case", "circuits")
    )
    assert issue.elements == ("unused (s, t)",)
    record = (
        "case 1 (down 'cut' in failure 'outage'): failure 'outage'"
        if when == "target"
        else "case 0: capture 'installed'"
    )
    assert issue.message == (
        f"question 'replay', study 0, {record} leaves 0.9 on 'unused' (9 of 100 circuits of 10), "
        "below one unit of the quantum 1 (units.resolution); "
        "write resolution: 0.5 (1/2) or finer, or use auto; "
        "at resolution 0.5 this capacity reads as 0.5"
    )


def test_recorded_reduction_refusal_keeps_auto_range_limit():
    doc = _circuit_network(3)
    doc["units"]["resolution"] = "auto"
    doc["network"]["nodes"].update(A={}, B={})
    doc["network"]["links"]["ab"] = {"ends": ["A", "B"], "capacity": 10**12}
    doc["network"]["links"]["st"].update(capacity=0.000001, via={"cut": 19, "spare": 1})
    _seal(doc)
    request = ask(build_model(doc), "replay")
    report = prepare_request(request).units_report
    assert (report.limited_by, report.q) == ("range", Fraction(1, 2097152))
    with pytest.raises(Refused) as refused:
        frontend.run(request, workers=1)
    (issue,) = refused.value.refusals
    assert issue.places[0].key_path == ("failures", "outage")
    assert issue.message == (
        "question 'replay', study 0, case 1 (down 'cut' in failure 'outage'): "
        "failure 'outage' leaves 0.00000005 on 'st' (1 of 20 circuits of 0.000001), "
        "below one unit of the quantum 1/2097152 (auto coarsened it to fit the 2^62-unit range); "
        "a finer resolution would exceed the units range"
    )
