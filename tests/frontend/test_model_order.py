"""Ties between equal options follow the model's own order of nodes and links."""

import json

import pytest
import yaml
from netlab_model import Refused, ask, attach, build_model, unfold_case

from ngraph import frontend
from ngraph.cli import main
from tests.prepared import prepare_request

SHORTEST_PATHS = {"net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}}


def _hops(low: int, high: int) -> dict:
    """A reaches B through hop[2] (capacity `low`) and hop[10] (capacity `high`)."""
    return {
        "units": {"resolution": 1},
        "network": {
            "nodes": {"A": {}, "B": {}, "hop": {"count": 10}},
            "links": {
                "to-2": {"ends": ["A", "hop[2]"], "capacity": low},
                "from-2": {"ends": ["hop[2]", "B"], "capacity": low},
                "to-10": {"ends": ["A", "hop[10]"], "capacity": high},
                "from-10": {"ends": ["hop[10]", "B"], "capacity": high},
            },
        },
        "domains": SHORTEST_PATHS,
        "demands": {"five": {"source": "A", "destination": "B", "rate": 5}},
        "questions": {"place": {"type": "placement", "demands": "five"}},
    }


def _delivered(document: dict, question: str = "place"):
    model = build_model(document)
    request = ask(model, question)
    return (
        attach(model, request, frontend.run(request)).studies[0].value("delivered", 0)
    )


@pytest.mark.parametrize(("low", "high", "delivered"), [(2, 10, 4), (10, 2, 5)])
def test_odd_unit_of_an_equal_split_goes_through_the_lower_counted_node(
    low, high, delivered
):
    # 5 units split 2 + 2 with the odd unit on hop[2], which precedes hop[10].
    # Capacity 2 there admits 2 + 2 = 4; capacity 10 there admits 3 + 2 = 5.
    # In text order hop[10] would come first and the two answers would swap.
    assert _delivered(_hops(low, high)) == [delivered]


def test_engine_nodes_follow_the_listed_model_order():
    model = build_model(
        {
            "network": {
                "nodes": {
                    "Z": {},
                    "a": {},
                    "B": {},
                    "é": {},
                    "pod": {"nodes": {"leaf": {"count": 11}, "Spine": {}}},
                    "n": {"count": 3},
                },
                "links": {"zl": {"ends": ["Z", "a"], "capacity": 1}},
            },
            "domains": SHORTEST_PATHS,
            "demands": {"d": {"source": "Z", "destination": "a", "rate": 1}},
            "questions": {"q": {"type": "placement", "demands": "d"}},
        }
    )
    expected = (
        "B",
        "Z",
        "a",
        "n[1]",
        "n[2]",
        "n[3]",
        "pod/Spine",
        *(f"pod/leaf[{i}]" for i in range(1, 12)),
        "é",
    )
    request = ask(model, "q")
    assert tuple(model.nodes.address(request.network.leaves)) == expected
    prepared = prepare_request(request)
    assert tuple(prepared.network.node_names.tolist()) == expected
    assert prepared._topology.node_names == expected


def _members() -> dict:
    return {
        "units": {"resolution": 1},
        "network": {
            "nodes": {"A": {}, "B": {}, "C": {}, "hop": {"count": 10}},
            "links": {
                "z-par": {"ends": ["A", "B"], "capacity": 2},
                "a-par": {"ends": ["A", "B"], "capacity": 10},
                "fan": {"ends": ["A", ["hop[10]", "hop[2]", "C"]], "capacity": 3},
                "bun": {"ends": [["hop[10]", "hop[2]"], "B"], "capacity": 4},
            },
        },
        "domains": SHORTEST_PATHS,
        "demands": {"five": {"source": "A", "destination": "B", "rate": 5}},
        "questions": {"place": {"type": "placement", "demands": "five"}},
    }


def test_links_reach_the_engine_in_the_listed_model_order():
    prepared = prepare_request(ask(build_model(_members()), "place"))
    topology = prepared._topology
    assert [topology._link_label(i) for i in range(7)] == [
        "a-par (A, B)",
        "bun (B, hop[2])",
        "bun (B, hop[10])",
        "fan (A, C)",
        "fan (A, hop[2])",
        "fan (A, hop[10])",
        "z-par (A, B)",
    ]
    # Each link's native edges carry its own ends and capacity.
    graph = topology.graph
    forward = topology.link_edges[:, 0]
    names = topology.node_names
    assert [
        (names[s], names[t], c)
        for s, t, c in zip(
            graph.edge_sources()[forward].tolist(),
            graph.edge_destinations()[forward].tolist(),
            graph.edge_capacity_units()[forward].tolist(),
            strict=True,
        )
    ] == [
        ("A", "B", 10),
        ("B", "hop[2]", 4),
        ("B", "hop[10]", 4),
        ("A", "C", 3),
        ("A", "hop[2]", 3),
        ("A", "hop[10]", 3),
        ("A", "B", 2),
    ]


def test_parallel_links_tie_in_model_order_not_declaration_order():
    # Only z-par and a-par join A and B. a-par is listed first, so it takes the odd
    # unit: 3 on capacity 10 and 2 on capacity 2 deliver 5. Declaration order
    # (z-par first) would put 3 on capacity 2 and deliver 4.
    document = _members()
    document["network"]["links"] = {
        name: document["network"]["links"][name] for name in ("z-par", "a-par")
    }
    document["network"]["nodes"] = {"A": {}, "B": {}}
    assert _delivered(document) == [5]


def test_engine_refusal_names_the_link_in_model_order():
    document = _hops(2, 10)
    document["network"]["links"]["to-2"]["metric"] = 0
    model = build_model(document)
    with pytest.raises(Refused, match="integer outside") as refusal:
        frontend.run(ask(model, "place"))
    (issue,) = refusal.value.refusals
    assert issue.places[0].key_path == ("network", "links", "to-2", "metric")
    assert issue.elements == ("to-2 (A, hop[2])",)
    document["network"]["links"]["to-2"]["metric"] = 1
    assert _delivered(document) == [4]


def test_first_of_several_invalid_metrics_is_the_first_link_in_model_order():
    # The model lists from-10, from-2, to-10, to-2; text order of the ends would
    # put to-2 (A, hop[2]) before from-10 (B, hop[10]).
    document = _hops(2, 10)
    for name in ("to-2", "from-10"):
        document["network"]["links"][name]["metric"] = 0
    request = ask(build_model(document), "place")
    for entry in (prepare_request, frontend.run):
        with pytest.raises(Refused, match="integer outside") as refusal:
            entry(request)
        (issue,) = refusal.value.refusals
        assert issue.elements == ("from-10 (B, hop[10])",)
        assert issue.places[0].key_path == ("network", "links", "from-10", "metric")


def test_wcmp_destination_tables_follow_node_order():
    document = {
        "units": {"resolution": 1},
        "network": {
            "nodes": {"S": {}, "A": {}, "T": {"count": 10}},
            "links": {
                "sa": {"ends": ["S", "A"], "capacity": 100},
                "a2": {"ends": ["A", "T[2]"], "capacity": 100},
                "a10": {"ends": ["A", "T[10]"], "capacity": 100},
            },
        },
        "domains": {
            "net": {
                "nodes": "**",
                "forwarding": {
                    "routing": "wcmp_controller",
                    "igp_domain": {"nodes": ["A"]},
                    "bgp_edge": {"nodes": ["S", "T[2]", "T[10]"]},
                },
            }
        },
        "demands": {
            "d2": {"source": "S", "destination": "T[2]", "rate": 1},
            "d10": {"source": "S", "destination": "T[10]", "rate": 1},
        },
        "questions": {"fit": {"type": "placement", "demands": ["d2", "d10"]}},
    }
    prepared = prepare_request(ask(build_model(document), "fit"))
    (roster,) = prepared.rosters.values()
    assert [t.destination for t in roster.controller_tables] == ["T[2]", "T[10]"]
    # Each table is built on full capacities: the order changes no delivery.
    assert _delivered(document, "fit") == [1, 1]


def _wcmp_group(share_b, failures: bool) -> dict:
    """S reaches T[2] and T[10] through A and B; group `out` splits S over sa and sb."""
    links = {"sa": ("S", "A"), "sb": ("S", "B")}
    for name, end in (("two", "T[2]"), ("ten", "T[10]")):
        links |= {f"{name}a": ("A", end), f"{name}b": ("B", end)}
    sb = {"link": "sb"} if share_b is None else {"link": "sb", "share": share_b}
    document = {
        "units": {"resolution": 1},
        "network": {
            "nodes": {"S": {}, "A": {}, "B": {}, "T": {"count": 10}},
            "links": {k: {"ends": list(v), "capacity": 20} for k, v in links.items()},
        },
        "domains": {
            "net": {
                "nodes": "**",
                "forwarding": {
                    "routing": "wcmp_controller",
                    "scope": "group",
                    "igp_domain": {"nodes": ["A", "B"]},
                    "bgp_edge": {"nodes": ["S", "T[2]", "T[10]"]},
                    "forwarding_groups": {
                        "out": {"router": "S", "groups": [{"link": "sa"}, sb]}
                    },
                },
            }
        },
        "demands": {
            "first": {"source": "S", "destination": "T[2]", "rate": 4},
            "other": {"source": "S", "destination": "T[10]", "rate": 6},
        },
        "questions": {"fit": {"type": "placement", "demands": "**"}},
    }
    if failures:
        document["failures"] = {"cut": {"links": "sa"}}
        document["questions"]["fit"]["failures"] = "cut"
    return document


def _published(tmp_path, document: dict) -> dict:
    path = tmp_path / "model.yaml"
    path.write_text(yaml.safe_dump(document, sort_keys=False))
    answers = tmp_path / "model.answers.json"
    main(["run", str(path), "--results", str(answers), "--quiet"])
    (answer,) = json.loads(answers.read_text())["answers"]
    return answer


ORDER = ["T[2]", "T[10]"]  # address order; text order would put T[10] first


def test_published_dead_caps_follow_destination_address_order(tmp_path):
    answer = _published(tmp_path, _wcmp_group(None, failures=True))
    healthy, cut = (unfold_case(answer, 0, index) for index in range(2))
    # With sa down, group 0 (sa) of S's two equal groups loses its share of 1/2.
    assert cut["dead_caps"] == [
        {
            "destination": end,
            "router": "S",
            "forwarding_group": "out",
            "group": 0,
            "cap": "1/2",
        }
        for end in ORDER
    ]
    assert healthy["dead_caps"] == []
    assert [d["delivered_units"] for d in healthy["demands"]] == [4, 6]
    assert [t["destination"] for t in answer["result"]["controller"]] == ORDER


def test_published_weight_approximations_follow_destination_address_order(tmp_path):
    # A share of 10^20 beside 1 cannot be held as an integer weight: each
    # destination's table reports its approximation.
    answer = _published(tmp_path, _wcmp_group(10**20, failures=False))
    assert [
        entry["label"] for entry in answer["units_report"]["weight_approximations"]
    ] == [f"controller.fit.{end}.router.S" for end in ORDER]
    assert [t["destination"] for t in answer["result"]["controller"]] == ORDER
