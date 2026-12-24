"""A placement request keeps one case axis, leaf losses and scoped link loads."""

from dataclasses import replace

import netlab_model as n
import numpy as np
import pytest

from ngraph import Outputs
from ngraph.analysis.units import UnitsSettings
from ngraph.frontend import run
from ngraph.model._typed_network import Network
from tests.prepared import prepare as ng_prepare


def _model(links, demands, questions, *, failures=None, domains=None):
    nodes = {node: {} for facts in links.values() for node in facts["ends"]}
    return n.build_model(
        {
            "units": {"resolution": 1},
            "network": {"nodes": nodes, "links": links},
            "domains": domains
            or {"net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}},
            "demands": demands,
            "questions": questions,
            **({"failures": failures} if failures is not None else {}),
        }
    )


def _d(source, destination, rate, **extra):
    return {"source": source, "destination": destination, "rate": rate, **extra}


def test_drop_uses_planned_admission_and_keeps_scope_loads():
    links = {
        "ac": {"ends": ["a", "c"], "capacity": 6},
        "ab": {"ends": ["a", "b"], "capacity": 10},
        "bc": {"ends": ["b", "c"], "capacity": 10},
    }
    questions = {"fit": {"type": "placement", "demands": "d", "failures": "blackhole"}}
    model = _model(
        links,
        {"d": _d("a", "c", 10)},
        questions,
        failures={"blackhole": {"links": "ac", "effect": "drop"}},
    )
    req = n.ask(model, "fit")
    result = run(req, outputs=Outputs(loads=True, drops_by_edge=True), workers=1)
    n.attach(model, req, result)
    (study,) = result.studies
    assert study.delivered.tolist() == [[6], [0]]
    assert study.lost_capacity.tolist() == [[4], [4]]
    assert study.lost_path.tolist() == [[0], [6]]
    assert study.leaf_amounts["lost_path"].tolist() == [[0], [6]]
    assert study.load_scopes == (("domain", "net"),)
    assert np.array_equal(study.scope_from_a.sum(axis=1), study.from_a)
    assert np.array_equal(study.scope_from_b.sum(axis=1), study.from_b)


def test_plan_metric_does_not_reach_replay(monkeypatch):
    from ngraph import Forwarding

    links = {
        "ac": {"ends": ["a", "c"], "capacity": 6},
        "ab": {"ends": ["a", "b"], "capacity": 10},
        "bc": {"ends": ["b", "c"], "capacity": 10},
    }
    questions = {"fit": {"type": "placement", "demands": "d", "failures": "blackhole"}}
    model = _model(
        links,
        {"d": _d("a", "c", 10)},
        questions,
        failures={"blackhole": {"links": "bc", "effect": "drop"}},
    )
    req = n.ask(model, "fit")
    (ac,) = model.links.rows(("ac",))
    a, c = model.nodes.rows(("a", "c"))
    req = replace(
        req,
        states=(
            replace(
                req.states[0], metric=((int(ac), int(a), 100), (int(ac), int(c), 100))
            ),
        ),
    )
    called = []
    actual = Forwarding._run

    def observe(self, **kw):
        assert self.case.metrics
        assert all(not case.metrics for case in kw["cases"])
        called.extend(kw["cases"])
        return actual(self, **kw)

    monkeypatch.setattr(Forwarding, "_run", observe)
    result = run(req, workers=1)
    assert len(called) == 1
    (study,) = result.studies
    assert study.delivered.tolist() == [[10], [0]]
    assert study.lost_path.tolist() == [[0], [10]]
    assert study.lost_capacity.tolist() == [[0], [0]]


def test_down_end_is_excused_from_offer():
    model = _model(
        {"ab": {"ends": ["a", "b"], "capacity": 10}},
        {"d": _d("a", "b", 6)},
        {"fit": {"type": "placement", "demands": "d", "failures": "cut"}},
        failures={"cut": {"nodes": "b"}},
    )
    req = n.ask(model, "fit")
    result = run(req, workers=1)
    n.attach(model, req, result)
    (study,) = result.studies
    assert study.delivered.tolist() == [[6], [0]]
    assert study.offered.tolist() == [[6], [0]]
    assert study.excused.tolist() == [[0], [6]]
    assert study.lost_path.tolist() == [[0], [0]]


def test_cli_publishes_answers_for_placement(tmp_path, capsys):
    import json

    from netlab_model import build_answers

    from ngraph.cli import main

    model = tmp_path / "source.yaml"
    model.write_text("""\
units: {resolution: 1}
network:
  nodes: {a: {}, b: {}}
  links: {ab: {ends: [a, b], capacity: 9}}
domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}
demands:
  a: {source: a, destination: b, rate: 10}
  b: {source: a, destination: b, rate: 10}
questions: {fit: {type: placement, demands: "**"}}
""")
    main(["run", str(model), "-r", "-", "--loads"])
    document = build_answers(json.loads(capsys.readouterr().out))
    assert document["schema"] == "netlab-answers/7"
    (answer,) = document["answers"]
    state = answer["result"]["studies"][0]["cases"][0]
    assert state["cause_weights"] == [{"causes": [], "weight": "1/1"}]
    assert [row["result"]["delivered_units"] for row in state["rows"]] == [5, 4]
    assert state["scopes"][0]["loads"] == {"ab": {"a": 9, "b": 0}}
    assert state["totals"]["unadmitted_units"] == 11


def test_installed_before_matches_diamond_without_recomputation():
    links = {
        "ab": {"ends": ["a", "b"], "capacity": 10},
        "bd": {"ends": ["b", "d"], "capacity": 10},
        "ac": {"ends": ["a", "c"], "capacity": 10},
        "cd": {"ends": ["c", "d"], "capacity": 10},
    }
    questions = {
        "normal": {"type": "placement", "demands": "d"},
        "cut": {"type": "placement", "demands": "d", "failures": "cut"},
        "kept": {
            "type": "placement",
            "demands": "d",
            "failures": "cut",
            "forwarding": {"from": "normal"},
        },
    }
    model = _model(
        links,
        {"d": _d("a", "d", 10)},
        questions,
        domains={
            "net": {
                "nodes": "**",
                "forwarding": {"routing": "shortest_paths", "admission": "none"},
            }
        },
        failures={"cut": {"links": "bd"}},
    )
    computed = run(n.ask(model, "cut"), workers=1)
    cut = computed.studies[0]
    assert computed.native.delivered.tolist() == [[10]]
    kept_request = n.ask(model, "kept")
    kept = run(kept_request, workers=1)
    n.attach(model, kept_request, kept)
    assert cut.delivered.tolist() == [[10], [10]]
    assert kept.studies[0].delivered.tolist() == [[10], [5]]
    assert kept.studies[0].leaf_amounts["lost_path"].tolist() == [[0], [5]]


def test_orders_scopes_by_identity_and_keeps_fullest_without_loads():
    links = {"wire": {"ends": ["a", "b"], "capacity": {"a": 10, "b": 0}}}
    domains = {
        "net": {
            "nodes": "**",
            "forwarding": {"routing": "shortest_paths"},
            "meshes": {
                "gold": {"demands": "meshed", "routing": "centralized_te", "count": 1}
            },
        }
    }
    question = {"type": "placement", "demands": "**", "max_utilization": 1}
    model = _model(
        links,
        {"default": _d("a", "b", 2), "meshed": _d("a", "b", 7)},
        {"fit": question},
        domains=domains,
    )
    req = n.ask(model, "fit")
    result = run(req, workers=1)
    assert n.attach(model, req, result).verdict == "held"
    (study,) = result.studies
    assert study.from_a is study.from_b is None
    wire = int(req.network.link_rows[0])
    sender = int(req.network.a[0])
    assert study.fullest == (n.Fullest((wire, sender), 9, 10),)
    (loaded,) = run(req, outputs=Outputs(loads=True), workers=1).studies
    by_scope = {
        scope: int(loaded.scope_from_a[0, i, 0])
        for i, scope in enumerate(loaded.load_scopes)
    }
    assert by_scope == {("mesh", "net/gold"): 7, ("domain", "net"): 2}
    assert loaded.from_a.tolist() == [[9]]
    assert loaded.from_b.tolist() == [[0]]


def test_address_tie_is_same_through_builder_and_file(tmp_path):
    import yaml

    entries = [
        ("x[10]", _d("a", "b", 10)),
        ("x[2]", _d("a", "b", 10)),
    ]
    doc = {
        "units": {"resolution": 1},
        "network": {
            "nodes": {"a": {}, "b": {}},
            "links": {"ab": {"ends": ["a", "b"], "capacity": 9}},
        },
        "domains": {
            "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
        },
        "questions": {"fit": {"type": "placement", "demands": ["x[10]", "x[2]"]}},
    }
    for pairs in (entries, entries[::-1]):
        doc["demands"] = {"x": {"count": 10, **_d("a", "b", 10)}, **dict(pairs)}
        path = tmp_path / "ranks.yaml"
        path.write_text(yaml.safe_dump(doc, sort_keys=False))
        for model in (n.read_model(path), n.build_model(doc)):
            request = n.ask(model, "fit")
            result = run(request, workers=1)
            n.attach(model, request, result)
            amounts = dict(
                zip(
                    model.demands.address(request.demands.rows),
                    result.studies[0].delivered[0],
                    strict=True,
                )
            )
            assert amounts == {"x[2]": 5, "x[10]": 4}


def test_successful_placement_holds_a_loss_bound_at_equality():
    links = {
        "a-wide": {"ends": ["a", "t"], "capacity": 10},
        "z-thin": {"ends": ["a", "t"], "capacity": 2},
    }
    questions = {"fit": {"type": "placement", "demands": "**", "max_loss": 2}}
    model = _model(links, {"a": _d("a", "t", 4), "b": _d("a", "t", 4)}, questions)
    req = n.ask(model, "fit")
    observed = run(req, workers=1)
    assert observed.studies[0].delivered.tolist() == [[3, 3]]
    assert n.attach(model, req, observed).verdict == "held"


def _recorded_producer_model(cut, *, contested=False):
    doc = {
        "units": {"resolution": 1},
        "network": {
            "nodes": {"a": {}, "b": {}, "t": {}},
            "links": {
                "direct": {"ends": ["a", "t"], "capacity": 6},
                "ab": {"ends": ["a", "b"], "capacity": 10},
                "bt": {"ends": ["b", "t"], "capacity": 10},
            },
        },
        "domains": {
            "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
        },
        "demands": {"d": _d("a", "t", 10)},
        "failures": {"cut": {"links": "bt"}},
    }
    if contested:
        doc["demands"]["extra"] = _d("a", "t", 10)
    digest = n.view_digest(n.build_model(doc))
    doc["results"] = {
        "detour": {
            "model": {"digest": digest},
            "forwarding": [
                {
                    "node": "a",
                    "domain": "net",
                    "destination": "t",
                    "next_hops": [{"link": "ab"}],
                },
                {
                    "node": "b",
                    "domain": "net",
                    "destination": "t",
                    "next_hops": [{"link": "bt"}],
                },
                {"node": "t", "domain": "net", "destination": "t", "action": "receive"},
            ],
        },
    }
    if not cut:
        doc["results"]["detour"]["case"] = {"down": ["direct"]}
    doc["questions"] = {
        "producer": {
            "type": "placement",
            "demands": "d",
            "forwarding": {"table": "detour"},
        },
        "consumer": {
            "type": "placement",
            "demands": "d",
            "forwarding": {"from": "producer"},
            **({"failures": "cut"} if cut else {}),
        },
    }
    if contested:
        for question in doc["questions"].values():
            question["demands"] = "**"
    return n.build_model(doc)


@pytest.mark.parametrize("cut", [False, True])
def test_installed_before_uses_recorded_producer_without_a_stored_answer(cut):
    model = _recorded_producer_model(cut)
    request = n.ask(model, "consumer")
    result = run(request, workers=1)
    (study,) = n.attach(model, request, result).studies
    assert result.studies[0].delivered.tolist() == ([[10], [0]] if cut else [[10]])
    assert result.studies[0].leaf_amounts["lost_path"].tolist() == (
        [[0], [10]] if cut else [[0]]
    )
    assert study.cases.links.targets_at(0).tolist() == []
    assert result.studies[0].tables[0].name == "detour"


def test_controlled_priority_readings_keep_the_same_post_placement_snapshot():
    model = _model(
        {
            "ab": {"ends": ["a", "b"], "capacity": 10},
            "bt": {"ends": ["b", "t"], "capacity": 10},
        },
        {
            "a": _d("a", "t", 8, priority=0),
            "b": _d("b", "t", 8, priority=0),
            "later": _d("a", "b", 3, priority=1),
        },
        {"fit": {"type": "placement", "demands": "**"}},
    )
    req = n.ask(model, "fit")
    result = run(req, outputs=Outputs(residual=True, saturated_boundary_edges=True))
    (study,) = n.attach(model, req, result).studies
    assert study.value("delivered", 0) == [5, 5, 3]
    assert [row.value.values.tolist() for row in study.output("residual", 0)] == [
        [[5, 0], [10, 10]],
        [[5, 0], [10, 10]],
        [[2, 0], [10, 10]],
    ]
    (wire,) = model.links.rows(("bt",))
    (sender,) = model.nodes.rows(("b",))
    assert study.output("saturated_boundary_edges", 0) == tuple(
        n.OutputRow(i, 0, (n.DirectedEdge(int(wire), int(sender)),)) for i in range(3)
    )


def test_installed_before_shares_the_capture_then_keeps_its_injections():
    model = _recorded_producer_model(True, contested=True)
    request = n.ask(model, "consumer")
    result = run(request)
    (study,) = n.attach(model, request, result).studies
    assert [study.leaf_value("admitted", case) for case in range(2)] == [[5, 5], [5, 5]]
    assert result.studies[0].delivered.tolist() == [[5, 5], [0, 0]]
    assert result.studies[0].lost_path.tolist() == [[0, 0], [5, 5]]
    assert [table.name for table in result.studies[0].tables] == ["detour", "detour"]


def test_capacity_refuses_aggregate_loads_with_the_contract_text():
    model = _model(
        {"ab": {"ends": ["a", "b"], "capacity": 10}},
        {},
        {"flow": {"type": "max_flow", "source": "a", "destination": "b"}},
    )
    req = n.ask(model, "flow")
    with pytest.raises(n.Refused) as refused:
        run(req, outputs=Outputs(loads=True))
    (issue,) = refused.value.refusals
    assert issue.message == (
        "cannot publish loads for independent capacity pairs; use edge_flows"
    )
    assert issue.places[0].key_path == ("questions", "flow")
    result = run(req, outputs=Outputs(edge_flows=True))
    assert result.studies[0].from_a.tolist() == [[[10]]]


def test_base_directional_capacity_is_reused_and_case_overlays_are_private(monkeypatch):
    import ngraph as ng
    from ngraph.frontend import _placement_reader as reader

    prepared = ng_prepare(
        Network(("a", "b"), (0,), (1,), ((10.5, 4),), (1,)),
        units=UnitsSettings(1),
    )
    real = reader.capacity_units
    calls = []

    def capacity_units(value, q, path):
        calls.append(value)
        return real(value, q, path)

    monkeypatch.setattr(reader, "capacity_units", capacity_units)
    base = reader._capacity_grid(prepared, ng.Case())
    assert base.tolist() == [[10, 4]] and not base.flags.writeable
    direction = ng.DirectedLink(0, 0)
    assert reader._capacity_grid(
        prepared, ng.Case(capacities={direction: 6.5})
    ).tolist() == [[6, 4]]
    assert reader._capacity_grid(prepared, ng.Case(edges=(direction,))).tolist() == [
        [0, 4]
    ]
    assert reader._capacity_grid(prepared, ng.Case()) is base
    assert base.tolist() == [[10, 4]]
    assert calls == [6.5]
