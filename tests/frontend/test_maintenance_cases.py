"""Maintenance state actions reach placement without being applied twice."""

import netlab_model as n
import pytest

from ngraph import Outputs
from ngraph.frontend import run


def _ask(
    links,
    maintenance,
    *,
    source="S",
    destination="T",
    policy="last_resort",
    routing="shortest_paths",
    **demand,
):
    model = n.build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {node: {} for link in links.values() for node in link["ends"]},
                "links": links,
            },
            "domains": {
                "net": {
                    "nodes": "**",
                    "forwarding": {"routing": routing},
                    "drain": {"soft": policy, "hard": "exclude"},
                }
            },
            "maintenance": maintenance,
            "demands": {
                "d": {"source": source, "destination": destination, "rate": 8, **demand}
            },
            "questions": {
                "fit": {
                    "type": "placement",
                    "demands": "d",
                    "maintenance": list(maintenance),
                }
            },
        }
    )
    return n.ask(model, "fit")


def _link(a, b, metric):
    return {"ends": [a, b], "metric": metric, "capacity": 10}


@pytest.mark.parametrize(
    ("drain", "policy"),
    [("soft", "last_resort"), ("soft", {"metric": 1000}), ("hard", "last_resort")],
)
def test_drain_yaml(drain, policy):
    request = _ask(
        {
            "sa": _link("S", "A", 10),
            "at": _link("A", "T", 10),
            "sb": _link("S", "B", 5),
            "bc": _link("B", "C", 5),
            "ct": _link("C", "T", 5),
        },
        {
            "upgrade": {
                "select": {"nodes": ["A", "B", "C"]},
                "phases": [{"drain": drain}],
            }
        },
        policy=policy,
    )
    result = run(request, outputs=Outputs(loads=True), workers=1)
    study = next(s for s in result.studies if len(request.states[s.state].tasks) == 3)
    links = request.model.links.address(request.network.link_rows)
    via_b = 8 if drain == "soft" and policy == "last_resort" else 0
    via_a = 8 if drain == "soft" and isinstance(policy, dict) else 0
    directed = zip(study.from_a[0], study.from_b[0], strict=True)
    assert dict(zip(links, directed, strict=True)) == {
        "sa": (0, via_a),
        "at": (via_a, 0),
        "sb": (0, via_b),
        "bc": (via_b, 0),
        "ct": (via_b, 0),
    }
    assert study.delivered.tolist() == [[8 if drain == "soft" else 0]]
    assert study.lost_path.tolist() == [[0 if drain == "soft" else 8]]
    assert study.excused.tolist() == [[0]]


def test_hard_drained_source_does_not_excuse_its_demand():
    request = _ask(
        {"st": _link("S", "T", 1)},
        {"upgrade": {"select": {"nodes": "S"}, "phases": [{"drain": "hard"}]}},
    )
    healthy, maintenance = run(request, workers=1).studies
    assert healthy.delivered.tolist() == [[8]]
    assert maintenance.offered.tolist() == [[8]]
    assert maintenance.delivered.tolist() == [[0]]
    assert maintenance.lost_path.tolist() == [[8]]
    assert maintenance.excused.tolist() == [[0]]


def test_duplicate_tasks_raise_a_directed_metric_once():
    selection = {"select": {"links": "st", "from": "S"}, "phases": [{"drain": "soft"}]}
    request = _ask(
        {"st": _link("S", "T", 3), "sx": _link("S", "X", 7), "xt": _link("X", "T", 8)},
        {"first": selection, "second": selection},
        policy={"metric": 10},
    )
    chosen = next(s for s in request.states if len(s.tasks) == 2)
    (st,) = request.model.links.rows(("st",))
    (sender,) = request.model.nodes.rows(("S",))
    assert chosen.metric == ((st, sender, 13),)
    result = run(request, outputs=Outputs(loads=True), workers=1)
    study = next(s for s in result.studies if len(request.states[s.state].tasks) == 2)
    links = request.model.links.address(request.network.link_rows)
    assert dict(zip(links, study.from_a[0], strict=True)) == {"st": 8, "sx": 0, "xt": 0}
    assert not study.from_b.any()


@pytest.mark.parametrize("policy", [{"metric": 10}, "last_resort"])
def test_node_prefix_steers_combined_tails(policy):
    request = _ask(
        {"sb": _link("S", "B", 1), "sc": _link("S", "C", 1)},
        {"work": {"select": {"nodes": "B"}, "phases": [{"drain": "soft"}]}},
        destination=["B", "C"],
        mode="combine",
        rate=10,
        policy=policy,
    )
    healthy, maintenance = run(request, outputs=Outputs(loads=True), workers=1).studies
    assert healthy.delivered.tolist() == maintenance.delivered.tolist() == [[10]]
    assert request.model.links.address(request.network.link_rows) == ["sb", "sc"]
    assert healthy.from_b.tolist() == [[5, 5]]
    assert maintenance.from_b.tolist() == [[0, 10]]
    assert not healthy.from_a.any()
    assert not maintenance.from_a.any()
    (b,) = request.model.nodes.rows(("B",))
    (sb,) = request.model.links.rows(("sb",))
    installed = request.states[maintenance.state]
    if isinstance(policy, dict):
        assert installed.metric == ((sb, b, 11),)
        assert installed.prefix_metric == ((b, 10),)
    else:
        assert installed.last_resort.nodes == (b,)
        assert installed.last_resort.edges == ((sb, b),)


@pytest.mark.parametrize(
    "routing, expected",
    [
        ("shortest_paths", {"sb": (0, 0), "sd": (0, 8), "dc": (0, 8)}),
        ("centralized_te", {"sb": (0, 8), "sd": (0, 0), "dc": (0, 0)}),
    ],
)
def test_address_and_direction_marks_from_drained_routers(routing, expected):
    request = _ask(
        {
            "sb": _link("S", "B", 1),
            "sd": _link("S", "D", 2),
            "dc": _link("D", "C", 2),
        },
        {"work": {"select": {"nodes": ["B", "D"]}, "phases": [{"drain": "soft"}]}},
        destination=["B", "C"],
        mode="combine",
        routing=routing,
    )
    result = run(request, outputs=Outputs(loads=True), workers=1)
    maintenance = next(
        s for s in result.studies if len(request.states[s.state].tasks) == 2
    )
    links = request.model.links.address(request.network.link_rows)
    assert (
        dict(
            zip(
                links,
                zip(maintenance.from_a[0], maintenance.from_b[0], strict=True),
                strict=True,
            )
        )
        == expected
    )
    assert maintenance.delivered.tolist() == [[8]]


def test_each_phase_of_work_on_a_cable_places_its_own_state():
    question = {"type": "placement", "demands": "d", "maintenance": {"dig": {"any": 1}}}
    cable = {"ends": ["x", "y"], "length": 1}
    ends = {"ends": ["A", "B"], "capacity": 10}
    model = n.build_model(
        {
            "units": {"resolution": 1},
            "physical": {"x": {}, "y": {}, "duct": cable, "spare": cable},
            "network": {
                "nodes": {"A": {"location": "x"}, "B": {"location": "y"}},
                "links": {
                    "whole": {**ends, "via": "duct"},
                    "half": {**ends, "via": {"duct": 1, "spare": 1}},
                },
            },
            "domains": {
                "net": {
                    "nodes": "**",
                    "forwarding": {"routing": "shortest_paths"},
                    "drain": {"soft": {"metric": 100}},
                }
            },
            "maintenance": {
                "dig": {
                    "select": {"physical": "duct"},
                    "phases": [{"drain": "soft"}, {"after": 600, "effect": "down"}],
                }
            },
            "demands": {"d": {"source": "A", "destination": "B", "rate": 8}},
            "questions": {"q": question},
        }
    )
    request = n.ask(model, "q")
    result = run(request, workers=1)
    # Drained, `whole` carries nothing and `half` all 8. Down, `half` keeps one circuit of 5.
    assert {
        request.states[study.state].tasks[0][3]: int(study.delivered[0, 0]) * result.q
        for study in result.studies
    } == {"soft": 8, "down": 5}
