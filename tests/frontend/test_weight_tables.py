"""What a named weight table means where it has no entry."""

import pytest
from netlab_model import Refused, ask, build_model

from ngraph import Outputs
from ngraph.frontend import run

DIAMOND = {"sa": ("S", "A"), "sb": ("S", "B"), "at": ("A", "T"), "bt": ("B", "T")}
PARALLEL = {"x": ("S", "T"), "y": ("S", "T")}


def answer(
    entries, *, links=DIAMOND, metrics=None, capacities=None, workers=1, **fields
):
    """Ask for S to T at rate 8; `entries` maps a router and link to a weight."""
    question = {"type": "placement", "demands": "d", **fields.pop("question", {})}
    forwarding = {
        "routing": "shortest_paths",
        "allocation": "weighted",
        "admission": "none",
        "edge_weights": "split",
        "weights": {
            "split": {
                "entries": [
                    {"router": router, "link": link, "value": value}
                    for (router, link), value in entries.items()
                ]
            }
        },
        **fields.pop("forwarding", {}),
    }
    model = build_model(
        {
            "network": {
                "nodes": {node: {} for ends in links.values() for node in ends},
                "links": {
                    name: {
                        "ends": list(ends),
                        "capacity": (capacities or {}).get(name, 10),
                        "metric": (metrics or {}).get(name, 1),
                    }
                    for name, ends in links.items()
                },
            },
            "domains": {
                "net": {
                    "nodes": "**",
                    "forwarding": forwarding,
                    "drain": {"soft": {"metric": 100}},
                }
            },
            "demands": {"d": {"source": "S", "destination": "T", "rate": 8}},
            "failures": {"one": {"links": "*", "any": 1}},
            "questions": {"q": question},
            **fields,
        }
    )
    outputs = Outputs(edge_flows=question["type"] == "placement")
    result = run(ask(model, "q"), outputs=outputs, workers=workers)
    return model, result


def delivered(result):
    (study,) = result.studies
    return [int(row[0] * result.q) for row in study.delivered]


def refusal(*args, **fields):
    with pytest.raises(Refused) as error:
        answer(*args, **fields)
    (item,) = error.value.refusals
    return item


ONE = {"question": {"failures": "one"}}
# Cases: healthy, at, bt, sa, sb.


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        # A and B write nothing, so each uses its only next hop.
        ({("S", "sa"): 3, ("S", "sb"): 1}, [8, 8, 8, 8, 8]),
        # With sa or at down, S has only a next hop of weight 0.
        (
            {("S", "sa"): 3, ("S", "sb"): 0, ("A", "at"): 1, ("B", "bt"): 1},
            [8, 0, 8, 0, 8],
        ),
        ({("S", "sa"): 0, ("S", "sb"): 0}, [0, 0, 0, 0, 0]),
        # S sends B its share. B drops it when its own next-hop weight is zero.
        ({("B", "bt"): 0}, [4, 0, 8, 0, 8]),
    ],
)
def test_a_router_without_entries_splits_equally_and_a_written_zero_carries_nothing(
    entries, expected
):
    _, result = answer(entries, **ONE)
    assert delivered(result) == expected


def test_weights_split_where_written_and_equally_elsewhere():
    model, result = answer({("S", "sa"): 3, ("S", "sb"): 1})
    rows = model.links.rows(("sa", "sb", "at", "bt"))
    (study,) = result.studies
    carried = (study.from_a[0] + study.from_b[0])[rows] * result.q
    assert carried.tolist() == [6, 2, 6, 2]
    model, result = answer({("A", "at"): 1})
    (study,) = result.studies
    carried = (study.from_a[0] + study.from_b[0])[rows] * result.q
    assert carried.tolist() == [4, 4, 4, 4]


@pytest.mark.parametrize(
    ("admission", "expected"),
    [
        ("none", [6, 2, 6, 0]),
        ("controlled", [3, 0, 3, 0]),
    ],
)
def test_downstream_zero_keeps_earlier_weights(admission, expected):
    model, result = answer(
        {("S", "sa"): 3, ("S", "sb"): 1, ("B", "bt"): 0},
        forwarding={"admission": admission},
        units={"resolution": 1},
    )
    (study,) = result.studies
    rows = model.links.rows(("sa", "sb", "at", "bt"))
    carried = (study.from_a[0] + study.from_b[0])[rows] * result.q
    assert carried.tolist() == expected
    assert delivered(result) == [expected[2]]
    assert study.lost_path.tolist() == [[8 - expected[2]]]
    assert study.lost_capacity.tolist() == [[0]]


@pytest.mark.parametrize(
    ("weights", "capacity", "arrived", "lost_capacity", "lost_path"),
    [
        ({("S", "sa"): 0, ("S", "sb"): 0}, 10, 0, 0, 8),
        ({("S", "sa"): 3, ("S", "sb"): 1, ("B", "bt"): 0}, 1, 1, 2, 5),
        ({("S", "sa"): 1, ("S", "sb"): 0}, 2, 2, 6, 0),
    ],
)
def test_controlled_separates_path_refusal_from_capacity(
    weights, capacity, arrived, lost_capacity, lost_path
):
    _, result = answer(
        weights,
        capacities={"at": capacity},
        forwarding={"admission": "controlled"},
        units={"resolution": 1},
    )
    (study,) = result.studies
    assert delivered(result) == [arrived]
    assert study.lost_capacity.tolist() == [[lost_capacity]]
    assert study.lost_path.tolist() == [[lost_path]]


def test_installed_before_preserves_the_controlled_path_refusal():
    placement = {"type": "placement", "demands": "d"}
    _, result = answer(
        {("B", "bt"): 0},
        forwarding={"admission": "controlled"},
        units={"resolution": 1},
        questions={
            "normal": placement,
            "q": {**placement, "forwarding": {"from": "normal"}},
        },
    )
    (study,) = result.studies
    assert delivered(result) == [1]
    assert study.lost_path.tolist() == [[7]]
    assert study.lost_capacity.tolist() == [[0]]


@pytest.mark.parametrize("kind", ["placement", "max_scale"])
def test_a_next_hop_without_an_entry_refuses_the_question(kind):
    fields = {"type": kind, "failures": "one"}
    if kind == "max_scale":
        fields["resolution"] = 0.25
    item = refusal({("S", "sa"): 3, ("A", "at"): 1, ("B", "bt"): 1}, question=fields)
    assert item.rule == "rule-refused"
    assert item.elements == ("S", "sb (B, S)")
    assert "'S'" in item.message and "'sb' without failures" in item.message
    assert item.places[0].key_path[-2:] == ("weights", "split")


@pytest.mark.parametrize("workers", [1, 4])
def test_a_next_hop_of_one_failure_only_refuses_the_question_and_names_it(workers):
    entries, far = {("S", "sa"): 3}, {"sb": 2}
    _, result = answer(entries, metrics=far)
    assert delivered(result) == [8]
    # Both at and sa leave S with sb alone. The first case is named.
    item = refusal(entries, metrics=far, workers=workers, **ONE)
    assert "'sb' with 'at' failed" in item.message
    assert item.places[1].key_path[:2] == ("failures", "one")


def test_a_router_that_the_traffic_does_not_reach_needs_no_entry():
    # With at down, A's own route to T goes back through S.
    entries = {("S", "sa"): 1, ("S", "sb"): 1, ("A", "at"): 1}
    _, result = answer(entries, **ONE)
    assert delivered(result) == [8] * 5


@pytest.mark.parametrize(
    ("phases", "effect"),
    [
        ([{"drain": "soft"}], ""),
        ([{"drain": "soft"}, {"after": 600, "effect": "down"}], " (soft)"),
    ],
)
def test_a_soft_drain_can_make_the_next_hop(phases, effect):
    fields = {
        "metrics": {"sb": 2},
        "maintenance": {"work": {"select": {"nodes": ["A"]}, "phases": phases}},
    }
    question = {"maintenance": {"work": {"any": 1}}}
    item = refusal({("S", "sa"): 3}, question=question, **fields)
    assert f"'sb' without failures during work: A{effect}." in item.message
    # The healthy network is not a case of this question.
    _, result = answer({("S", "sb"): 3}, question=question, **fields)
    assert len(result.studies) == len(phases)
    for study in result.studies:
        assert [int(units) * result.q for units in study.delivered.ravel()] == [8]


def test_parallel_links_are_separate_next_hops():
    assert refusal({("S", "x"): 1}, links=PARALLEL).elements == ("S", "y (S, T)")
    one = {"parallel_edges": False}
    _, result = answer({("S", "x"): 1}, links=PARALLEL, forwarding=one)
    assert delivered(result) == [8]
    item = refusal({("S", "x"): 1}, links=PARALLEL, forwarding=one, **ONE)
    assert "'y' with 'x' failed" in item.message


@pytest.mark.parametrize(
    "tie_break", ["higher_capacity", "higher_available_capacity", "higher_headroom"]
)
def test_every_candidate_of_a_choice_by_capacity_needs_an_entry(tie_break):
    forwarding = {"parallel_edges": False, "tie_break": tie_break}
    entries = {("S", "x"): 1}
    item = refusal(entries, links=PARALLEL, forwarding=forwarding)
    assert item.elements == ("S", "y (S, T)")
    entries["S", "y"] = 1
    _, result = answer(entries, links=PARALLEL, forwarding=forwarding)
    assert delivered(result) == [8]


def test_scale_uses_the_same_table():
    # 12 splits 9 to 3; 14 would put 10.5 on sa. One branch alone carries 10.
    _, result = answer(
        {("S", "sa"): 3, ("S", "sb"): 1},
        question={"type": "max_scale", "failures": "one", "resolution": 0.25},
    )
    (study,) = result.studies
    assert [float(scale) for scale in study.scale] == [1.5, 1.25, 1.25, 1.25, 1.25]


@pytest.mark.parametrize(("resolution", "expected"), [(1, 0.125), ("auto", None)])
def test_scale_stops_before_a_share_falls_into_a_zero_weight_row(resolution, expected):
    _, result = answer(
        {("B", "bt"): 0},
        question={"type": "max_scale", "resolution": 0.125, "up_to": 2},
        units={"resolution": resolution},
    )
    (study,) = result.studies
    assert tuple(study.scale) == (expected,)


def test_capacity_weights_need_no_entries():
    forwarding = {"routing": "shortest_paths", "allocation": "weighted"}
    model = build_model(
        {
            "network": {
                "nodes": {"S": {}, "T": {}},
                "links": {
                    "x": {"ends": ["S", "T"], "capacity": 30},
                    "y": {"ends": ["S", "T"], "capacity": 10},
                },
            },
            "domains": {"net": {"nodes": "**", "forwarding": forwarding}},
            "demands": {"d": {"source": "S", "destination": "T", "rate": 8}},
            "questions": {"q": {"type": "placement", "demands": "d"}},
        }
    )
    result = run(ask(model, "q"), outputs=Outputs(edge_flows=True))
    (study,) = result.studies
    carried = (study.from_a[0] + study.from_b[0]) * result.q
    assert carried[model.links.rows(("x", "y"))].tolist() == [6, 2]
