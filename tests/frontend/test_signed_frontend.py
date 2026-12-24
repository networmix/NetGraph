"""Model-to-engine boundaries, exact searches and maintenance verdicts."""

from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import netlab_model as nm
import numpy as np
import pytest
import yaml

import ngraph as ng
from ngraph import frontend
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.frontend import _bridge
from ngraph.model._typed_network import Network
from ngraph.results import PreparationScope
from tests.prepared import prepare as ng_prepare
from tests.prepared import prepare_request


def _diamond(capacity=11, rate=10):
    return {
        "units": {"resolution": 1 / 4096},
        "network": {
            "nodes": {name: {} for name in "ABCD"},
            "links": {
                name: {"ends": list(name.upper()), "capacity": capacity}
                for name in ("ab", "ac", "bd", "cd")
            },
        },
        "domains": {
            "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
        },
        "demands": {"d": {"source": "A", "destination": "D", "rate": rate}},
        "questions": {
            "scaled": {"type": "placement", "demands": "d", "scale": "most"},
            "most": {"type": "max_scale", "resolution": 0.01, "demands": "d"},
            "flow": {"type": "max_flow", "source": "A", "destination": "D"},
        },
    }


def _attach(model, name, **options):
    request = nm.ask(model, name)
    return nm.attach(model, request, frontend.run(request, **options))


def test_model_numbers_reach_the_engine_as_exact_amounts(tmp_path):
    source = """\
units: {resolution: 1}
network:
  nodes: {A: {}, B: {}}
  links:
    fast: {ends: [A, B], capacity: 1, metric: 10}
    slow: {ends: [A, B], capacity: 1, metric: 12}
    tiny: {ends: [A, B], capacity: 1.1, metric: 100}
domains:
  net:
    nodes: "**"
    meshes:
      te: {demands: d, count: 2, routing: distributed_te, max_stretch: 1.2}
demands:
  d: {source: A, destination: B, rate: 0.144999999999999999, scale: 100}
questions:
  fit: {type: placement, demands: d}
"""
    path = tmp_path / "model.yaml"
    path.write_text(source)
    models = nm.read_model(path), nm.build_model(yaml.safe_load(source))
    assert nm.view_digest(models[0]) == nm.view_digest(models[1])
    for model in models:
        request = nm.ask(model, "fit")
        (wire,) = model.links.rows(["tiny"])
        column = tuple(request.network.link_rows).index(wire)
        assert request.network.capacity.from_a.value_at(column) == Fraction(11, 10)
        assert request.demands.rate.value_at(0) == Fraction(29, 200)
        assert request.forwarding_models[0].options["max_stretch"] == Fraction(6, 5)
        assert request.network.units.precision == Fraction(1, 1000)

        result = frontend.run(request, workers=1, outputs=ng.Outputs(loads=True))
        (study,) = nm.attach(model, request, result).studies
        assert study.value("offered", 0) == [15]
        assert study.value("delivered", 0) == [2]
        assert {
            (row.link, row.from_): row.value
            for row in study.load_rows(0, request.network.link_rows)
        } == {
            ("fast", "A"): 1,
            ("fast", "B"): 0,
            ("slow", "A"): 1,
            ("slow", "B"): 0,
            ("tiny", "A"): 0,
            ("tiny", "B"): 0,
        }


def test_diamond_search_prepares_once_and_feeds_placement(monkeypatch):
    model = nm.build_model(_diamond())
    assert nm.question_order(model) == ("flow", "most", "scaled")
    assert nm.question_order(model, ("scaled",)) == ("most", "scaled")
    request = nm.ask(model, "most")
    real_prepare = _bridge._bind_columns
    builds = []

    def prepare(*args, **kwargs):
        builds.append(args[0].network)
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(_bridge, "_bind_columns", prepare)
    result = frontend.run(request, workers=1, outputs=ng.Outputs(loads=True))
    assert len(builds) == 1
    assert result.token is request.token
    (native,) = result.native
    assert native.scale == Fraction(11, 5)
    assert native.history[native.best_probe].totals.feasible
    assert native.stop_reason == "resolution" and not hasattr(native, "status")
    assert native.best.outputs.loads is not None
    attached = nm.attach(model, request, result)
    scaled = nm.ask(model, "scaled", answers={"most": attached})
    (study,) = frontend.run(scaled).studies
    assert int(study.offered[0, 0]) * result.q == 10 * attached.scalar
    np.testing.assert_array_equal(study.offered, study.delivered)


@pytest.mark.parametrize(
    ("resolution", "expected"),
    [(0.25, Fraction(3, 2)), (0.125, Fraction(13, 8))],
)
def test_dependent_placement_uses_the_largest_authored_grid_factor(
    resolution, expected
):
    doc = _diamond()
    doc["network"]["links"] = {"ad": {"ends": ["A", "D"], "capacity": 17}}
    doc["questions"]["most"]["resolution"] = resolution
    doc["units"] = {"resolution": 1}
    model = nm.build_model(doc)
    answer = _attach(model, "most", workers=2)
    (native,) = answer.native
    assert native.scale == answer.scalar == expected
    assert native.stop_reason == "resolution"
    request = nm.ask(model, "scaled", answers={"most": answer})
    assert request.scale == expected
    result = frontend.run(request)
    (study,) = result.studies
    from math import ceil

    assert int(study.offered[0, 0]) == ceil(10 * expected)
    assert int(study.delivered[0, 0]) == ceil(10 * expected)


def test_toy_scale_is_the_largest_grid_factor_at_most_16_over_3():
    doc = _diamond(rate=3)
    doc["network"]["links"] = {"ad": {"ends": ["A", "D"], "capacity": 16}}
    answer = _attach(nm.build_model(doc), "most")
    (native,) = answer.native
    assert native.scale == answer.scalar == Fraction(533, 100)
    assert [(p.scale, p.outcome) for p in native.history] == [
        (Fraction(534, 100), "infeasible"),
        (Fraction(533, 100), "feasible"),
    ]


def test_search_sees_drop_delivery_and_cannot_use_an_alternate_route():
    doc = _diamond(capacity=10)
    doc["network"]["links"]["ac"]["metric"] = 2
    doc["failures"] = {"drop": {"links": "ab", "effect": "drop"}}
    doc["questions"]["most"]["failures"] = "drop"
    model = nm.build_model(doc)
    answer = _attach(model, "most", workers=2)
    assert tuple(record.scale for record in answer.native) == (1, None)
    assert answer.scalar is None
    with pytest.raises(nm.Refused, match="feasible scale.*most"):
        nm.ask(model, "scaled", answers={"most": answer})


def test_internal_typeerror_propagates_and_argument_checks_precede_preparation(
    monkeypatch,
):
    request = nm.ask(nm.build_model(_diamond()), "most")

    def broken(*args, **kwargs):
        raise TypeError("planted internal engine failure")

    monkeypatch.setattr(_bridge, "_bind_columns", broken)
    with pytest.raises(ng.InputTypeError) as error:
        frontend.run(None)
    assert error.value.path == ("request",)
    with pytest.raises(TypeError, match="planted internal engine failure") as error:
        frontend.run(request)
    assert type(error.value) is TypeError
    with pytest.raises(ng.InputTypeError) as error:
        frontend.run(request, workers=True)
    assert error.value.path == ("workers",)


def test_engine_order_maps_capacity_refusal_to_authored_link():
    doc = {
        "units": {"resolution": 1},
        "network": {
            "nodes": {name: {} for name in "ABCD"},
            "links": {
                "a-authored-first": {"ends": ["C", "D"], "capacity": 10},
                "z-engine-first": {"ends": ["A", "B"], "capacity": 2**62},
            },
        },
        "questions": {"flow": {"type": "max_flow", "source": "A", "destination": "B"}},
    }
    request = nm.ask(nm.build_model(doc), "flow")
    for entry in (prepare_request, frontend.run):
        with pytest.raises(nm.Refused) as refused:
            entry(request)
        (issue,) = refused.value.refusals
        assert issue.rule == "engine-refused"
        assert issue.places[0].key_path == (
            "network",
            "links",
            "z-engine-first",
            "capacity",
        )
        assert isinstance(refused.value.__cause__, ng.UnitRangeError)
        # z-engine-first is the model's second link, so the engine reads it at index 1.
        assert refused.value.__cause__.path == ("network", "link_capacity", 1)


def test_case_refusals_in_order_then_retry():
    net = Network(("A", "B"), (0, 0), (1, 1), (2, 10), (1, 1))
    prepared = ng_prepare(net, units=UnitsSettings(1))
    query = CapacityQuery(
        (ng.Flow((0,), (1,)),), ng.ForwardingModel(ng.CentralizedTE("optimized"))
    )
    invalid = ng.Case(capacities={1: 11})
    valid = ng.Case(links=(0,))
    with pytest.raises(ng.InputError) as caught:
        query.run(prepared, cases=(ng.Case(links=(2,)), invalid))
    assert (caught.value.path, caught.value.reason, caught.value.value) == (
        ("cases", 0, "links", 0),
        "unknown link",
        2,
    )
    with pytest.raises(ng.InputError) as caught:
        query.run(prepared, cases=(valid, invalid))
    assert (caught.value.path, caught.value.reason, caught.value.value) == (
        ("cases", 1, "capacities", 1),
        "capacity exceeds the prepared link capacity",
        11,
    )
    assert query.run(
        prepared, cases=(valid, ng.Case(capacities={1: 10}))
    ).delivered.tolist() == [[10], [12]]


@pytest.mark.parametrize(
    ("extra", "resolution", "q", "amount", "delivered"),
    [
        (False, "auto", Fraction(1, 32768), 3277, 3276),
        (True, "auto", Fraction(1, 16777216), 1677722, 1677721),
        (False, 1 / 1024, Fraction(1, 1024), 103, 102),
    ],
)
def test_e09_prepares_replay_quantum_without_roster_or_evaluation(
    extra, resolution, q, amount, delivered, monkeypatch
):
    fixtures = yaml.safe_load(
        Path(__file__).with_name("fixtures").joinpath("cases-tables.yaml").read_text()
    )
    (source,) = next(
        case for case in fixtures["cases"] if case["id"].startswith("E09-")
    )["docs"]
    doc = yaml.safe_load(source)
    doc["questions"].pop("n")
    doc["questions"]["q"]["demands"] = "**"
    doc["units"] = {"resolution": resolution}
    if extra:
        doc["demands"]["zz-self"] = {"source": "s", "destination": "s", "rate": 0.0001}
    base = {
        key: value for key, value in doc.items() if key not in {"results", "questions"}
    }
    doc["results"]["one"]["model"]["digest"] = nm.view_digest(nm.build_model(base))
    model = nm.build_model(doc)
    request = nm.ask(model, "q")
    with monkeypatch.context() as patch:

        def unexpected(*args, **kwargs):
            pytest.fail("prepare evaluated the table")

        patch.setattr(_bridge, "_evaluate_recorded", unexpected)
        prepared = prepare_request(request)
    assert prepared.q == q and not prepared.rosters
    assert prepared.units_report.scope == PreparationScope((), ())
    assert list(request.pairs.units(q)) == [amount]
    report = prepared.units_report
    assert report.split_bound.count == 3
    if extra:
        assert report.input_bound.path == ("request", "demands", "rate", 1)
        assert report.input_bound.amount == Fraction(1, 10000)
    result = frontend.run(request)
    assert result.q == q and result.native is None
    assert int(result.studies[0].delivered[0, 0]) == delivered
    (reading,) = nm.attach(model, request, result).studies
    assert len(reading.loaded(0)) == 1


def test_projected_leaf_values_and_failed_destination_accounting():
    doc = {
        "units": {"resolution": 1},
        "network": {
            "nodes": {name: {} for name in ("a1", "a2", "b1", "b2")},
            "links": {
                "first": {"ends": ["a1", "b1"], "capacity": 8},
                "second": {"ends": ["a2", "b2"], "capacity": 3},
            },
        },
        "domains": {
            "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
        },
        "demands": {
            "d": {
                "source": ["a1", "a2"],
                "destination": ["b1", "b2"],
                "mode": "pairwise",
                "rate": 24,
                "priority": 0,
            },
            "extra": {"source": "a1", "destination": "b1", "rate": 2, "priority": 1},
        },
        "failures": {"cut": {"links": "first"}, "end": {"nodes": "b1"}},
        "questions": {
            "fit": {"type": "placement", "demands": "**", "failures": ["cut", "end"]}
        },
    }
    model = nm.build_model(doc)
    request = nm.ask(model, "fit")
    result = frontend.run(request)
    cut, end = nm.attach(model, request, result).studies
    assert cut.leaf_value("delivered", 0) == [6, 0, 0, 3, 2]
    assert cut.leaf_value("delivered", 1) == [0, 0, 0, 3, 0]
    assert cut.leaf_value("lost_path", 0) == [0, 6, 6, 0, 0]
    assert cut.value("delivered", 0) == [9, 2]
    assert end.value("excused", 1)[1] == 2
    faulty = replace(
        result.studies[0],
        leaf_amounts={
            **result.studies[0].leaf_amounts,
            "delivered": np.zeros((2, 4), dtype=np.int64),
        },
    )
    with pytest.raises(ValueError, match="leaf"):
        nm.attach(model, request, replace(result, studies=(faulty, result.studies[1])))


def _maintenance_bounds(*, in_turn=False):
    """Work on two parallel links: at once, or one link at a time under a limit."""
    doc = yaml.safe_load(
        """
network:
  nodes: {A: {}, B: {}, C: {}}
  links:
    ab-small: {ends: [A, B], capacity: 4, attrs: {bundle: ab}}
    ab-large: {ends: [A, B], capacity: 6, attrs: {bundle: ab}}
    bc: {ends: [B, C], capacity: 8}
domains:
  net: {nodes: '**', forwarding: {routing: shortest_paths}, drain: {hard: exclude}}
demands:
  ac: {source: A, destination: C, rate: 9}
failures:
  any-link: {links: '**', any: 1}
maintenance:
  swap: {select: {links: [ab-small, ab-large]}, phases: [{drain: hard}]}
questions:
  survive-one-cut: {type: placement, demands: ac, failures: [any-link], max_loss: 5}
  each-swap: {type: placement, demands: ac, maintenance: {swap: {any: 1}}, max_loss: 5}
  whole-swap: {type: placement, demands: ac, maintenance: [swap], max_loss: 5}
"""
    )
    if in_turn:
        doc["domains"]["bundle"] = {
            "links": {"links": "**", "match": {"attrs.bundle": "ab"}},
            "max_unavailable": {"links": 1},
        }
    return doc


def test_maintenance_loss_bounds():
    model = nm.build_model(_maintenance_bounds())
    in_turn = nm.build_model(_maintenance_bounds(in_turn=True))
    expected = [
        (model, "survive-one-cut", "violated", [((), "any-link", 3, 9, 5)]),
        (model, "each-swap", "held", []),
        (
            model,
            "whole-swap",
            "violated",
            [(("ab-large", "ab-small"), None, 0, 9, 5)],
        ),
        (in_turn, "whole-swap", "held", []),
    ]
    for source, name, verdict, rows in expected:
        answer = _attach(source, name, workers=2)
        assert answer.verdict == verdict
        assert all(v.bound == "max_loss" for v in answer.violating)
        assert [
            (tuple(task[2] for task in v.state), v.study, v.case, v.value, v.limit)
            for v in answer.violating
        ] == rows


def test_fullest_direction_has_the_same_verdict_with_and_without_public_loads():
    doc = _maintenance_bounds()
    doc["network"]["links"].pop("ab-small")
    doc.pop("maintenance")
    doc.pop("failures")
    doc["network"]["links"]["ab-large"]["capacity"] = 10
    doc["demands"]["ac"]["rate"] = 6
    doc["questions"] = {
        "fill": {"type": "placement", "demands": "ac", "max_utilization": 0.5}
    }
    model = nm.build_model(doc)
    request = nm.ask(model, "fill")
    (wire,) = model.links.rows(("bc",))
    (sender,) = model.nodes.rows(("B",))
    seen = []
    for keep in (False, True):
        result = frontend.run(request, outputs=ng.Outputs(loads=keep))
        (study,) = result.studies
        assert (study.from_a is not None) == keep
        (fullest,) = study.fullest
        assert fullest.edge == (wire, sender)
        assert (
            int(fullest.load) * result.q == 6 and int(fullest.capacity) * result.q == 8
        )
        answer = nm.attach(model, request, result)
        assert answer.verdict == "violated"
        (row,) = answer.violating
        assert (row.bound, row.value, row.limit) == (
            "max_utilization",
            Fraction(3, 4),
            Fraction(1, 2),
        )
        seen.append(row)
    assert seen[0] == seen[1]


def test_plan_states_with_one_additional_cut_have_exactly_four_violations():
    doc = yaml.safe_load(
        """
units: {resolution: 1}
network:
  nodes: {A: {}, B: {attrs: {site: west}}, C: {attrs: {site: west}}, D: {}, E: {attrs: {site: east}}}
  links:
    ab: {ends: [A, B], capacity: 10}
    bd: {ends: [B, D], capacity: 10}
    ac: {ends: [A, C], capacity: 6}
    cd: {ends: [C, D], capacity: 6}
    ae: {ends: [A, E], capacity: 6}
    ed: {ends: [E, D], capacity: 6}
domains:
  net: {nodes: '**', forwarding: {routing: shortest_paths}, drain: {hard: exclude}}
  west: {nodes: {nodes: '**', match: {attrs.site: west}}, max_unavailable: {nodes: 1}}
  east: {nodes: {nodes: '**', match: {attrs.site: east}}, max_unavailable: {nodes: 1}}
maintenance:
  upgrade: {select: {nodes: [B, C, E]}, phases: [{drain: hard}]}
failures:
  one-cut: {links: '**', any: 1}
demands:
  gold: {source: A, destination: D, rate: 6, priority: 0}
  bulk: {source: A, destination: D, rate: 4, priority: 1}
questions:
  each-task: {type: placement, demands: '**', failures: [one-cut], maintenance: {upgrade: {any: 1}}, max_loss: [{demands: gold, limit: 0}]}
  plan-worst: {type: placement, demands: '**', failures: [one-cut], maintenance: [upgrade], max_loss: [{demands: gold, limit: 0}]}
"""
    )
    model = nm.build_model(doc)
    each = _attach(model, "each-task")
    assert each.verdict == "held" and each.violating == ()
    plan = _attach(model, "plan-worst")
    assert plan.verdict == "violated"
    assert [
        (
            tuple(task[2] for task in v.state),
            nm.cause_labels(
                model,
                plan.studies[
                    next(i for i, s in enumerate(plan.studies) if s.state == v.state)
                ].cases.causes[v.case],
            ),
            v.key,
            v.value,
        )
        for v in plan.violating
    ] == [
        (("B", "E"), (("one-cut", "ac"),), 0, 6),
        (("B", "E"), (("one-cut", "cd"),), 0, 6),
        (("C", "E"), (("one-cut", "ab"),), 0, 6),
        (("C", "E"), (("one-cut", "bd"),), 0, 6),
    ]


def test_ordering_refuses_an_unknown_selection_and_a_forwarding_cycle():
    model = nm.build_model(_diamond())
    with pytest.raises(nm.Refused, match="missing"):
        nm.question_order(model, ("missing",))
    doc = _diamond()
    doc["questions"] = {
        "one": {"type": "placement", "demands": "d", "forwarding": {"from": "two"}},
        "two": {"type": "placement", "demands": "d", "forwarding": {"from": "one"}},
    }
    with pytest.raises(nm.Refused) as refused:
        nm.question_order(nm.build_model(doc))
    assert "one" in str(refused.value) and "two" in str(refused.value)


@pytest.mark.parametrize(
    "entry",
    [
        lambda p: PlacementQuery("roster").run(p),
        lambda p: CapacityQuery((), ng.ForwardingModel(ng.ShortestPaths())).run(p),
    ],
)
def test_query_entries_refuse_an_invalid_preparation_before_dereferencing(entry):
    with pytest.raises(ng.InputTypeError) as refusal:
        entry(None)
    assert refusal.value.path == ("prepared",)


def test_scale_searches_each_maintenance_state_with_its_drains():
    doc = _diamond(capacity=10)
    doc["domains"]["net"]["drain"] = {"hard": "exclude"}
    doc["maintenance"] = {
        "drain": {"select": {"nodes": "B"}, "phases": [{"drain": "hard"}]}
    }
    doc["questions"]["most"]["maintenance"] = ["drain"]
    model = nm.build_model(doc)
    request = nm.ask(model, "most")
    result = frontend.run(request, workers=1)
    assert [study.scale for study in result.studies] == [(2,), (1,)]
    healthy, maintained = result.native
    assert healthy.best.cases[0].nodes == ()
    assert maintained.best.cases[0].nodes == (1,)
    assert nm.attach(model, request, result).scalar == 1


def test_group_label_order_agrees_for_placement_and_recorded_table():
    doc = yaml.safe_load(
        """
units: {resolution: 1}
network:
  nodes:
    x1: {attrs: {group: z}}
    x2: {attrs: {group: a}}
    y1: {attrs: {group: z}}
    y2: {attrs: {group: a}}
  links:
    p1: {ends: [x1, y1], capacity: 10}
    p2: {ends: [x2, y2], capacity: 3}
domains:
  net: {nodes: '**', forwarding: {routing: shortest_paths}}
demands:
  cross:
    source: {nodes: [x1, x2], group_by: attrs.group}
    destination: {nodes: [y1, y2], group_by: attrs.group}
    group_mode: per_group
    mode: pairwise
    rate: 20
"""
    )
    doc["results"] = {
        "given": {
            "model": {"digest": nm.view_digest(nm.build_model(doc))},
            "forwarding": [
                {
                    "node": "x1",
                    "domain": "net",
                    "destination": "y1",
                    "next_hops": [{"link": "p1"}],
                },
                {
                    "node": "x2",
                    "domain": "net",
                    "destination": "y2",
                    "next_hops": [{"link": "p2"}],
                },
                {
                    "node": "y1",
                    "domain": "net",
                    "destination": "y1",
                    "action": "receive",
                },
                {
                    "node": "y2",
                    "domain": "net",
                    "destination": "y2",
                    "action": "receive",
                },
            ],
        }
    }
    doc["questions"] = {
        "native": {"type": "placement", "demands": "cross"},
        "replay": {
            "type": "placement",
            "demands": "cross",
            "forwarding": {"table": "given"},
        },
    }
    model = nm.build_model(doc)
    for name in ("native", "replay"):
        request = nm.ask(model, name)
        (study,) = _attach(model, name).studies
        identity = [
            (model.nodes.address(leaf.source), model.nodes.address(leaf.destination))
            for leaf in request.leaves
        ]
        assert identity == [(["x2"], ["y2"]), (["x1"], ["y1"])]
        assert study.leaf_value("delivered", 0) == [3, 10]
        assert study.value("delivered", 0) == [13]


def test_query_units_refusal_precedes_binding_unknown_node():
    prepared = ng_prepare(
        Network(("A", "B"), (0,), (1,), (2,), (1,)), units=UnitsSettings(1)
    )
    query = CapacityQuery(
        (ng.Flow((0,), (2,)),), ng.ForwardingModel(ng.ShortestPaths()), offer=2**62
    )
    with pytest.raises(ng.UnitRangeError) as refusal:
        query.run(prepared)
    assert refusal.value.path == ("query", "offer")


def test_placement_inherits_the_quantum_of_its_scale_answer():
    doc = {
        "network": {
            "nodes": {n: {} for n in ("T", "U", "X", "Y")},
            "links": {
                "xt": {"ends": ["X", "T"], "capacity": 1000},
                "yt": {"ends": ["Y", "T"], "capacity": 1000},
                "yu": {"ends": ["Y", "U"], "capacity": 21095 / 1024},
            },
        },
        "domains": {
            "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
        },
        "demands": {
            "small": {"source": "X", "destination": "T", "rate": 1},
            "wide": {
                "source": "Y",
                "destination": ["T", "U"],
                "rate": 80,
                "mode": "pairwise",
            },
        },
        "questions": {
            "most": {"type": "max_scale", "resolution": 0.000001, "demands": "**"},
            "scaled": {"type": "placement", "demands": "**", "scale": "most"},
            "literal": {"type": "placement", "demands": "**", "scale": 135011 / 262144},
        },
    }
    model = nm.build_model(doc)
    search = nm.ask(model, "most")
    found = frontend.run(search, evidence=True)
    answer = nm.attach(model, search, found)
    assert (answer.scalar, answer.q) == (Fraction(515026, 10**6), Fraction(1, 1024))
    (probe,) = found.native
    assert probe.best.reference.tolist() == [528, 21096, 21095]

    dependent = nm.ask(model, "scaled", answers={"most": answer})
    assert dependent.network.units.resolution == answer.q
    report = prepare_request(dependent).units_report
    assert (report.q, report.mode, report.limited_by) == (
        answer.q,
        "manual",
        "declared",
    )
    result = frontend.run(dependent, evidence=True)
    (study,) = result.studies
    assert result.q == answer.q == result.evidence.units_report.q
    assert study.offered.tolist() == study.delivered.tolist() == [[528, 42191]]
    assert list(dependent.pairs.units()) == [528, 21096, 21095]

    literal = frontend.run(nm.ask(model, "literal"))
    (study,) = literal.studies
    # At twice the resolution the odd split becomes 42191 / 42191, but
    # the second link has 42190 units at that q.
    assert literal.q == Fraction(1, 2048)
    assert study.offered.tolist() == [[1055, 84382]]
    assert study.delivered.tolist() == [[1055, 84381]]


def test_a_declared_resolution_must_match_the_scale_answer():
    doc = _diamond()
    doc["units"] = {"resolution": 1}
    model = nm.build_model(doc)
    answer = _attach(model, "most")
    matching = nm.ask(model, "scaled", answers={"most": answer})
    assert frontend.run(matching).q == 1
    with pytest.raises(nm.Refused) as refused:
        nm.ask(model, "scaled", answers={"most": replace(answer, q=Fraction(1, 2))})
    (issue,) = refused.value.refusals
    assert (issue.rule, issue.message, issue.elements) == (
        "range",
        "Scale answer quantum 1/2 differs from units.resolution 1",
        ("scaled", "most"),
    )
    assert issue.places[0].key_path == ("questions", "scaled", "scale")
