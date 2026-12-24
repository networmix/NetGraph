"""Run NetLab-Model's demand exclusion examples through the NetGraph bridge."""

from dataclasses import replace
from fractions import Fraction

import pytest
import yaml
from netlab_model import Refused, ask, attach, build_model, view_digest

from ngraph import Outputs
from ngraph.analysis.capacity import CapacityQuery
from ngraph.frontend import run

LEASED = """
network:
  nodes: {A: {}, B: {}, C: {}}
  links:
    L: {ends: [A, C], capacity: 10, attrs.leased: true}
    ab: {ends: [A, B], capacity: 10}
    bc: {ends: [B, C], capacity: 10}
domains: {net: {nodes: '**', forwarding: {routing: shortest_paths}}}
demands:
  user: {source: A, destination: C, rate: 6, priority: 0}
  bulk:
    priority: 1
    exclude: {links: '**', match: {attrs.leased: true}}
    demands:
      replication: {source: A, destination: C, rate: 8}
failures: {cut-ab: {links: ab}}
questions:
  fit: {type: placement, demands: '**', failures: [cut-ab]}
  most: {type: max_scale, resolution: 0.01, demands: '**'}
  flow: {type: max_flow, source: A, destination: C, exclude: L, failures: [cut-ab]}
"""

PLANES = """
network:
  nodes: {S: {}, R: {}, T: {}}
  links:
    sr1: {ends: [S, R], capacity: 7, metric: 2, attrs.plane: 1}
    rt1: {ends: [R, T], capacity: 7, metric: 2, attrs.plane: 1}
    sr2: {ends: [S, R], capacity: 11, metric: 1, attrs.plane: 2}
    rt2: {ends: [R, T], capacity: 11, metric: 1, attrs.plane: 2}
domains: {net: {nodes: '**', forwarding: {routing: shortest_paths}}}
demands:
  blue: {source: S, destination: T, rate: 6}
failures: {cut-sr1: {links: sr1}}
questions: {fit: {type: placement, demands: '**', failures: [cut-sr1]}}
"""

ONE_LINK = """
units: {resolution: 1}
network:
  nodes: {A: {}, C: {}}
  links: {L: {ends: [A, C], capacity: 10}}
domains: {net: {nodes: '**', forwarding: {routing: shortest_paths}}}
demands:
  bulk:
    demands:
      replication: {source: A, destination: C, rate: 8, exclude: L}
questions:
  snapshot: {type: placement, demands: bulk}
  replay: {type: placement, demands: bulk, forwarding: {from: snapshot}}
  recorded: {type: placement, demands: bulk, forwarding: {table: inst}}
results:
  inst:
    forwarding:
      - {node: A, domain: net, destination: C, action: drop}
"""


def _answer(model, question, **options):
    request = ask(model, question)
    result = run(request, workers=1, **options)
    return request, attach(model, request, result), result.native


def _demands(request, study, quantity, case):
    names = request.model.demands.address(request.demands.rows)
    return dict(zip(names, study.value(quantity, case), strict=True))


def _loads(request, study, case):
    return {
        row.link: row.value
        for row in study.load_rows(case, request.network.link_rows)
        if row.value
    }


@pytest.mark.parametrize("exclude", [None, "leased", "direction"])
def test_leased_link_placement_and_scale(exclude):
    data = yaml.safe_load(LEASED)
    if exclude is None:
        del data["demands"]["bulk"]["exclude"]
        del data["questions"]["flow"]["exclude"]
    elif exclude == "direction":
        data["demands"]["bulk"]["exclude"] = {"links": "L", "from": "A"}
    model = build_model(data)
    request, answer, _ = _answer(
        model, "fit", outputs=Outputs(loads=True, cost_distribution=True)
    )
    (study,) = answer.studies
    bulk = "bulk/replication"
    for case in range(2):
        healthy = case == 0
        assert _demands(request, study, "delivered", case) == {
            "user": 6,
            bulk: (8 if healthy else 0) if exclude else 4,
        }
        assert _demands(request, study, "lost_capacity", case) == {
            "user": 0,
            bulk: 0 if exclude else 4,
        }
        assert _demands(request, study, "lost_path", case) == {
            "user": 0,
            bulk: 8 if exclude and not healthy else 0,
        }
        expected_loads = {"L": 6 if exclude else 10}
        if exclude and healthy:
            expected_loads.update(ab=8, bc=8)
        assert _loads(request, study, case) == expected_loads
    names = model.demands.address(request.demands.rows)
    assert {
        names[row.position]: tuple(bin_.cost for bin_ in row.value.bins)
        for row in study.output("cost_distribution", 0)
    } == {"user": (1,), bulk: (2 if exclude else 1,)}
    _, answer, _ = _answer(model, "most")
    assert answer.studies[0].value("scale", 0) == (
        Fraction(5, 4) if exclude else Fraction(71, 100)
    )
    if exclude == "direction":
        replication = data["demands"]["bulk"]["demands"]["replication"]
        replication.update(source="C", destination="A")
        request, answer, _ = _answer(
            build_model(data), "fit", outputs=Outputs(loads=True)
        )
        for case in range(2):
            assert _demands(request, answer.studies[0], "delivered", case) == {
                "user": 6,
                bulk: 8,
            }
            directions = {
                (row.link, row.from_, row.to): row.value
                for row in answer.studies[0].load_rows(case, request.network.link_rows)
                if row.value
            }
            assert directions == {("L", "A", "C"): 6, ("L", "C", "A"): 8}


def test_excluding_an_empty_link_holder_leaves_traffic_unrestricted():
    data = yaml.safe_load(LEASED)
    data["units"] = {"resolution": 1}
    data["network"]["links"]["trunk"] = {
        "ends": ["A", "C"],
        "links": {"wire": {"ends": ["A", "C"], "capacity": 5, "count": 0}},
    }
    data["demands"]["bulk"]["exclude"] = "trunk"
    data["questions"] = {
        "fit": {"type": "placement", "demands": "**"},
        "flow": {
            "type": "max_flow",
            "source": "A",
            "destination": "C",
            "exclude": "trunk",
        },
    }
    model = build_model(data)

    request, answer, _ = _answer(model, "fit")
    (study,) = answer.studies
    assert _demands(request, study, "delivered", 0) == {
        "user": 6,
        "bulk/replication": 4,
    }

    _, answer, native = _answer(model, "flow")
    (study,) = answer.studies
    assert study.value("flow", 0) == [20]
    assert native.delivered.tolist() == [[20]]


@pytest.mark.parametrize("exclude", [True, False])
def test_max_flow_reference_and_drain_only_fallback(monkeypatch, exclude):
    data = yaml.safe_load(LEASED)
    if not exclude:
        del data["questions"]["flow"]["exclude"]
    data["domains"]["net"]["drain"] = {"hard": "exclude"}
    data["maintenance"] = {
        "cut": {"select": {"links": "ab"}, "phases": [{"drain": "hard"}]}
    }
    drained = {**data["questions"]["flow"], "maintenance": {"cut": {"any": 1}}}
    del drained["failures"]
    data["questions"]["flow-drained"] = drained

    fallback = []
    original = CapacityQuery.run

    def track(query, *args, **kwargs):
        fallback.append(kwargs.get("cases"))
        return original(query, *args, **kwargs)

    monkeypatch.setattr(CapacityQuery, "run", track)
    model = build_model(data)
    for question, observations in (
        ("flow", [10, 0] if exclude else [20, 10]),
        ("flow-drained", [0] if exclude else [10]),
    ):
        _, answer, native = _answer(model, question)
        (study,) = answer.studies
        assert [study.value("flow", i) for i in range(len(observations))] == [
            [value] for value in observations
        ]
        assert (native.delivered * answer.q).tolist() == [[10 if exclude else 20]]
        assert len(fallback) == (0 if question == "flow" else 1)


@pytest.mark.parametrize(
    ("exclude", "cuts"),
    [
        pytest.param("L", ("ab", "bc"), id="two-studies"),
        pytest.param("B", ("L",), id="excluded-node"),
        pytest.param({"links": "L", "from": "A"}, ("ab",), id="excluded-direction"),
    ],
)
def test_max_flow_exclusion_holds_in_every_failure_study(exclude, cuts):
    data = yaml.safe_load(LEASED)
    data["units"] = {"resolution": 1}
    del data["demands"]["bulk"]["exclude"]
    data["failures"] = {f"cut-{link}": {"links": link} for link in cuts}
    data["questions"] = {
        "flow": {
            **data["questions"]["flow"],
            "exclude": exclude,
            "failures": list(data["failures"]),
        }
    }

    _, answer, native = _answer(build_model(data), "flow")
    assert tuple(study.name for study in answer.studies) == tuple(data["failures"])
    for study in answer.studies:
        assert study.value("flow", 0) == [10]
        assert study.value("flow", 1) == [0]
    assert native.delivered.tolist() == [[10]]


def test_max_flow_hard_drain_keeps_the_reverse_direction_open():
    data = yaml.safe_load(LEASED)
    data["units"] = {"resolution": 1}
    del data["demands"]["bulk"]["exclude"]
    data["domains"]["net"]["drain"] = {"hard": "exclude"}
    data["maintenance"] = {
        "work": {"select": {"links": "L", "from": "A"}, "phases": [{"drain": "hard"}]}
    }
    data["questions"] = {
        name: {
            "type": "max_flow",
            "source": source,
            "destination": destination,
            "maintenance": {"work": {"any": 1}},
        }
        for name, source, destination in (("flow", "A", "C"), ("back", "C", "A"))
    }
    model = build_model(data)
    for name, expected in (("flow", 10), ("back", 20)):
        _, answer, native = _answer(model, name)
        (study,) = answer.studies
        assert study.value("flow", 0) == [expected]
        assert native.delivered.tolist() == [[20]]


def test_max_flow_combines_all_three_exclusion_columns():
    model = build_model(
        yaml.safe_load("""
network:
  nodes: {sites: {nodes: {A: {}, B: {}, C: {}}}}
  links:
    ab: {ends: [sites/A, sites/B], capacity: 11}
    bc: {ends: [sites/B, sites/C], capacity: 11}
    whole: {ends: [sites/A, sites/C], capacity: 7}
    directed: {ends: [sites/C, sites/A], capacity: 5}
    spare: {ends: [sites/A, sites/C], capacity: 3}
questions:
  forward:
    {type: max_flow, source: sites/A, destination: sites/C,
     exclude: [sites/B, whole, {links: directed, from: sites/A}]}
  reverse:
    {type: max_flow, source: sites/C, destination: sites/A,
     exclude: [sites/B, whole, {links: directed, from: sites/A}]}
""")
    )
    for question, expected in (("forward", 3), ("reverse", 8)):
        _, answer, native = _answer(model, question)
        assert answer.studies[0].value("flow", 0) == [expected]
        assert (native.delivered * answer.q).tolist() == [[expected]]


@pytest.mark.parametrize(
    ("exclude", "expected_loads"),
    [
        (None, ({"sr2": 6, "rt2": 6}, {"sr2": 6, "rt2": 6})),
        ({"links": "**", "match": {"attrs.plane": 2}}, ({"sr1": 6, "rt1": 6}, {})),
        ("R", ({}, {})),
    ],
)
def test_planes_at_shared_router(exclude, expected_loads):
    data = yaml.safe_load(PLANES)
    if exclude is not None:
        data["demands"]["blue"]["exclude"] = exclude
    request, answer, _ = _answer(build_model(data), "fit", outputs=Outputs(loads=True))
    (study,) = answer.studies
    for case, loads in enumerate(expected_loads):
        assert _loads(request, study, case) == loads
        assert _demands(request, study, "delivered", case) == {
            "blue": 6 if loads else 0
        }
        assert _demands(request, study, "lost_path", case) == {
            "blue": 0 if loads else 6
        }


@pytest.mark.parametrize(
    ("resolution", "split", "exclude", "user", "bulk", "loads"),
    [
        (1, False, False, 4, 6, {"L": 10}),
        (1, False, True, 4, 6, {"ab": 10, "bc": 10}),
        (1, True, False, 4, 6, {"L": 10}),
        (1, True, True, 6, 8, {"L": 6, "ab": 8, "bc": 8}),
        (
            "auto",
            False,
            True,
            Fraction(4389, 1024),
            Fraction(5851, 1024),
            {"ab": 10, "bc": 10},
        ),
    ],
)
def test_shared_and_separate_meshes(resolution, split, exclude, user, bulk, loads):
    data = yaml.safe_load(LEASED)
    data["units"] = {"resolution": resolution}
    data["demands"]["bulk"]["priority"] = 0
    if not exclude:
        del data["demands"]["bulk"]["exclude"]
    selects = {"te-user": "user", "te-bulk": "bulk"} if split else {"te": "**"}
    data["domains"]["net"]["meshes"] = {
        mesh: {"demands": selection, "count": 1, "routing": "centralized_te"}
        for mesh, selection in selects.items()
    }
    data["questions"] = {"fit": {"type": "placement", "demands": "**"}}
    request, answer, _ = _answer(build_model(data), "fit", outputs=Outputs(loads=True))
    (study,) = answer.studies
    assert _demands(request, study, "delivered", 0) == {
        "user": user,
        "bulk/replication": bulk,
    }
    assert _loads(request, study, 0) == loads


@pytest.mark.parametrize("admission", ["controlled", "none"])
def test_one_link_computed_and_recorded_losses(admission):
    data = yaml.safe_load(ONE_LINK)
    data["domains"]["net"]["forwarding"]["admission"] = admission
    table = data["results"]["inst"]
    table["model"] = {"digest": view_digest(build_model(data))}
    model = build_model(data)

    computed = {"offered": 8, "delivered": 0, "lost_path": 8, "lost_capacity": 0}
    recorded = {**computed, "dropped": 8}
    if admission == "controlled":
        recorded.update(admitted=0, unadmitted=8, dropped=0, lost_path=0)
    for question, totals in (
        ("snapshot", computed),
        ("replay", computed),
        ("recorded", recorded),
    ):
        request, answer, _ = _answer(model, question)
        (study,) = answer.studies
        for field, value in totals.items():
            assert _demands(request, study, field, 0) == {"bulk/replication": value}

    table["forwarding"] = [
        {
            "node": "A",
            "domain": "net",
            "destination": "C",
            "next_hops": [{"link": "L"}],
        },
        {"node": "C", "domain": "net", "destination": "C", "action": "receive"},
    ]
    with pytest.raises(Refused) as refused:
        ask(build_model(data), "recorded")
    (issue,) = refused.value.refusals
    assert issue.rule == "rule-refused"
    assert issue.elements == ("inst", "bulk/replication", "L (A, C)", "A")
    assert issue.places[0].key_path[:3] == ("results", "inst", "forwarding")
    assert issue.places[0].key_path[3].position == 0


@pytest.mark.parametrize(("question", "field"), [("fit", "demands"), ("flow", "flows")])
def test_request_requires_exclusion_columns(question, field):
    model = build_model(yaml.safe_load(LEASED))
    request = ask(model, question)
    assert run(request, workers=1).native is not None
    columns = replace(getattr(request, field))
    object.__delattr__(columns, "exclude")
    with pytest.raises(AttributeError, match="exclude"):
        run(replace(request, **{field: columns}), workers=1)
