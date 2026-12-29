"""Feed the module real native searches in its study and case order."""

from dataclasses import replace
from fractions import Fraction
from importlib.metadata import version
from math import ceil
from pathlib import Path

import pytest
from netlab_model import (
    PlacementTotals,
    ask,
    attach,
    build_model,
    cause_labels,
    project_answers,
    read_model,
)

import ngraph as ng
from ngraph import frontend
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.prepared import prepare as ng_prepare
from tests.prepared import run_scale

WIRES = (
    ("ab", (0, 1), 10),
    ("bd", (1, 3), 4),
    ("ac", (0, 2), 3),
    ("cd", (2, 3), 8),
)
NODES = tuple("abcd")


def model_and_native():
    model = build_model(
        {
            "network": {
                "nodes": {name: {} for name in NODES},
                "links": {
                    name: {"ends": [NODES[a], NODES[b]], "capacity": capacity}
                    for name, (a, b), capacity in WIRES
                },
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"ad": {"source": "a", "destination": "d", "rate": 2}},
            "failures": {
                "any-link": {"links": "**", "any": 1},
                "both-outgoing": {"links": ["ab", "ac"], "any": "all"},
            },
            "questions": {
                "worst": {
                    "type": "max_scale",
                    "resolution": 0.01,
                    "demands": "ad",
                    "failures": ["any-link"],
                },
                "unreachable": {
                    "type": "max_scale",
                    "resolution": 0.01,
                    "demands": "ad",
                    "failures": ["any-link", "both-outgoing"],
                },
            },
        }
    )
    net = Network(
        NODES,
        tuple(a for _, (a, _), _ in WIRES),
        tuple(b for _, (_, b), _ in WIRES),
        tuple(capacity for _, _, capacity in WIRES),
        (1,) * len(WIRES),
    )
    demands = (
        Demand("ad", 2, ng.Flow((0,), (3,)), ng.ForwardingModel(ng.ShortestPaths())),
    )
    return model, ng_prepare(net, demands={"ad": demands})


def test_fixed_route_bisection_attaches_with_the_actual_adjacent_probe():
    model = build_model(
        {
            "network": {
                "nodes": {name: {} for name in NODES},
                "links": {
                    "ab": {"ends": ["a", "b"], "capacity": 100},
                    "bc": {"ends": ["b", "c"], "capacity": 2},
                    "cd": {"ends": ["c", "d"], "capacity": 100},
                },
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"ad": {"source": "a", "destination": "d", "rate": 1}},
            "questions": {
                "scale": {"type": "max_scale", "resolution": 1, "demands": "ad"}
            },
        }
    )
    request = ask(model, "scale")
    result = frontend.run(request)
    assert attach(model, request, result).scalar == 2
    (native,) = result.native
    assert native.bound == 3 and len(native.history) < 12
    probe = next(p for p in native.history if p.scale == native.bound)
    assert probe.outcome == "infeasible"
    assert probe.totals.reference_request_units * result.q == 3
    assert probe.totals.delivered_units * result.q == 2


@pytest.mark.parametrize(
    "name, expected", [("worst", Fraction(3, 2)), ("unreachable", None)]
)
def test_module_takes_the_least_native_factor_unless_any_eligible_case_has_none(
    name, expected
):
    model, p = model_and_native()
    request = ask(model, name)
    native = []
    wire_index = {name: index for index, (name, _, _) in enumerate(WIRES)}
    expected_at = {
        (): 3,
        ("ab",): Fraction(3, 2),
        ("bd",): Fraction(3, 2),
        ("ac",): 2,
        ("cd",): 2,
        ("ab", "ac"): None,
    }
    for requested in request.studies:
        names = [
            tuple(sorted(wire for _, wire in cause_labels(model, causes)))
            for causes in requested.cases.causes
        ]
        cases = tuple(
            ng.Case(links=tuple(wire_index[name] for name in down)) for down in names
        )
        answers = run_scale(MaxScaleQuery("ad"), p, cases=cases)
        scales = tuple(a.scale for a in answers)
        assert scales == tuple(expected_at[down] for down in names)
        for analysis, case in zip(answers, cases, strict=True):
            if analysis.scale is not None:
                assert analysis.best.cases == (case,)
            else:
                assert analysis.best is None and analysis.stop_reason == "resolution"
        native.extend(answers)
    results = tuple(native)
    observed = frontend.run(request, workers=2)
    assert observed.token is request.token
    assert tuple(item.scale for item in observed.native) == tuple(
        analysis.scale for analysis in results
    )
    assert all(isinstance(item, ng.MaxScaleAnalysis) for item in observed.native)
    assert attach(model, request, observed).scalar == expected


@pytest.mark.parametrize("resolution", [1, Fraction(1, 4096)])
def test_diamond_factor_never_hides_an_offer_remainder(resolution):
    model = build_model(
        {
            "units": {"resolution": float(resolution)},
            "network": {
                "nodes": {name: {} for name in "ABCD"},
                "links": {
                    a + b: {"ends": [a, b], "capacity": 11}
                    for a, b in ("AB", "BD", "AC", "CD")
                },
            },
            "domains": {
                "net": {
                    "nodes": "**",
                    "forwarding": {"routing": "shortest_paths", "admission": "none"},
                }
            },
            "rules": [
                {"nodes": "**", "set": {"local_repair": False, "switchover": False}}
            ],
            "demands": {"d": {"source": "A", "destination": "D", "rate": 10}},
            "failures": {"cut": {"links": "BD"}},
            "questions": {
                "margin": {
                    "type": "max_scale",
                    "resolution": 0.01,
                    "demands": "d",
                    "failures": ["cut"],
                }
            },
        }
    )
    request = ask(model, "margin")
    result = frontend.run(request)
    assert tuple(case.scale for case in result.native) == (
        Fraction(11, 5),
        Fraction(11, 10),
    )
    assert attach(model, request, result).scalar == Fraction(11, 10)
    for case, capacity in zip(result.native, (22, 11), strict=True):
        best = case.history[case.best_probe]
        assert best.totals.reference_request_units == capacity / resolution
        assert best.totals.delivered_units == capacity / resolution
        next_probe = next(
            probe
            for probe in case.history
            if probe.scale == case.scale + Fraction(1, 100)
        )
        assert not next_probe.totals.feasible


def test_loads_of_each_case_are_those_of_a_placement_at_its_scale():
    nodes = {name: {} for name in "abcxyz"}
    shortest = {"routing": "shortest_paths"}
    question = {"demands": "**", "failures": "one"}
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": nodes,
                "links": {
                    "ab": {"ends": ["a", "b"], "capacity": 10},
                    "ac": {"ends": ["a", "c"], "capacity": 6},
                    "bc": {"ends": ["b", "c"], "capacity": 6, "metric": 2},
                    "xy": {"ends": ["x", "y"], "capacity": 12},
                },
            },
            "domains": {
                "left": {"nodes": ["a", "b", "c"], "forwarding": shortest},
                "right": {"nodes": ["x", "y"], "forwarding": shortest},
            },
            "demands": {
                "ab": {"source": "a", "destination": "b", "rate": 2},
                "xy": {"source": "x", "destination": "y", "rate": 2},
            },
            "failures": {"one": {"links": ["ab", "xy"], "any": 1}},
            "questions": {
                "most": {"type": "max_scale", "resolution": 1, "up_to": 9} | question,
                "fixed": {"type": "placement"} | question,
            },
        }
    )
    request = ask(model, "most")
    result = frontend.run(
        request, workers=1, outputs=ng.Outputs(loads=True), evidence=True
    )
    answer = attach(model, request, result)
    (study,) = answer.studies
    # Healthy, ab fits 5 times. Without it, the path over c fits 3 times.
    assert [study.value("scale", case) for case in range(3)] == [5, 3, None]
    rows = tuple(map(int, request.network.link_rows))
    fixed = ask(model, "fixed")
    for case, scale in enumerate((5, 3)):
        at_scale = replace(fixed, scale=scale)
        placed = attach(
            model,
            at_scale,
            frontend.run(at_scale, workers=1, outputs=ng.Outputs(loads=True)),
        )
        for scope in study.scopes:
            assert study.loads(case, rows, scope=scope) == placed.studies[0].loads(
                case, rows, scope=scope
            )
    assert study.loads(1, rows, scope=("domain", "left"))[1] == {0: 6, 2: 0}
    with pytest.raises(ValueError, match="case 2 has no scale"):
        study.loads(2, rows)

    versions = {name: version(name) for name in ("ngraph", "netgraph-core")}
    document = project_answers(model, (answer,), versions=versions)
    cases = document["answers"][0]["result"]["studies"][0]["cases"]
    left, right = cases[0]["scopes"]
    assert left["scope"] == {"kind": "domain", "address": "left"}
    assert left["loads"]["ab"] == {"a": 10, "b": 0}
    assert right["loads"]["xy"] == {"x": 10, "y": 0}
    assert "scopes" not in cases[2]


def test_down_ends_are_excused_in_scale_but_drains_and_drops_are_not():
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {name: {} for name in ("M1", "M2", "M3", "B")},
                "links": {
                    name: {"ends": [name, "B"], "capacity": capacity}
                    for name, capacity in (("M1", 66), ("M2", 33), ("M3", 100))
                },
            },
            "domains": {
                "net": {
                    "nodes": "**",
                    "forwarding": {"routing": "shortest_paths"},
                    "drain": {"hard": "exclude"},
                }
            },
            "demands": {
                name: {"source": name, "destination": "B", "rate": rate}
                for name, rate in (("M1", 60), ("M2", 30), ("M3", 10))
            },
            "failures": {
                "down": {"nodes": "M3"},
                "drop": {"nodes": "M3", "effect": "drop"},
                "cut": {"links": "M3"},
            },
            "maintenance": {
                "work": {"select": {"nodes": "M3"}, "phases": [{"drain": "hard"}]}
            },
            "questions": {
                "placement": {
                    "type": "placement",
                    "demands": "**",
                    "failures": ["down"],
                },
                "margin": {
                    "type": "max_scale",
                    "resolution": 0.01,
                    "demands": "**",
                    "failures": ["down", "drop", "cut"],
                },
                "drained": {
                    "type": "max_scale",
                    "resolution": 0.01,
                    "demands": "**",
                    "maintenance": ["work"],
                },
            },
        }
    )
    placement = frontend.run(ask(model, "placement"), evidence=True)
    (study,) = placement.studies
    assert study.offered[1].tolist() == [60, 30, 0]
    assert study.excused[1].tolist() == [0, 0, 10]
    assert study.evidence[1].totals.reference_request_units == 90
    request = ask(model, "margin")
    result = frontend.run(request, evidence=True)
    (_, down, _, dropped, _, cut) = result.native
    assert down.scale == Fraction(11, 10)
    assert down.history[down.best_probe].totals == PlacementTotals(
        99, 99, 0, 0, 0, 0, Fraction(1), True
    )
    assert down.best.reference.tolist() == [66, 33, 11]
    for case in (dropped, cut, frontend.run(ask(model, "drained")).native[1]):
        assert case.scale is None
        (first,) = case.history
        assert case.bound == first.scale == Fraction(1, 100)
        assert first.totals.reference_request_units == 3
        assert not first.totals.feasible
    assert attach(model, request, result).scalar is None


def test_dependent_literal_and_probe_ask_the_same_ceiling_offer():
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"A": {}, "T": {}},
                "links": {"at": {"ends": ["A", "T"], "capacity": 4}},
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "A", "destination": "T", "rate": 12}},
            "questions": {
                "max": {
                    "type": "max_scale",
                    "resolution": 0.26,
                    "up_to": 0.26,
                    "demands": "d",
                },
                "literal": {"type": "placement", "demands": "d", "scale": 0.26},
                "dependent": {"type": "placement", "demands": "d", "scale": "max"},
            },
        }
    )
    scale = Fraction(13, 50)
    request = ask(model, "max")
    result = frontend.run(request)
    assert result.native[0].best.reference.tolist() == [4]
    prior = attach(model, request, result)
    assert prior.scalar == scale
    for name in ("literal", "dependent"):
        request = ask(model, name, answers={"max": prior})
        assert request.pairs.demand_units(1) == (4,)
        (study,) = frontend.run(request).studies
        assert study.offered.tolist() == study.delivered.tolist() == [[4]]


@pytest.mark.parametrize(
    ("up_to", "factor", "reason"),
    [
        (None, Fraction(2), "resolution"),
        (1.5, Fraction(3, 2), "up_to"),
        (4, Fraction(2), "resolution"),
    ],
)
def test_scale_grid_proves_off_grid_capacity_at_and_beyond_the_written_bound(
    up_to, factor, reason
):
    question = {"type": "max_scale", "demands": "d", "resolution": 0.5}
    if up_to is not None:
        question["up_to"] = up_to
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"A": {}, "T": {}},
                "links": {"at": {"ends": ["A", "T"], "capacity": 7}},
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "A", "destination": "T", "rate": 3}},
            "questions": {"scale": question},
        }
    )
    request = ask(model, "scale")
    for evidence in (False, True):
        result = frontend.run(request, workers=1, evidence=evidence)
        answer = attach(model, request, result)
        assert answer.scalar == factor
        assert type(result.q) is Fraction and result.q == 1
        if evidence:
            assert result.evidence.units_report.q == result.q
        (study,) = result.studies
        witness = study.evidence[0].search
        assert witness.stop_reason == reason
        assert witness.bound == (None if reason == "up_to" else Fraction(5, 2))
        best = witness.history[witness.best_probe]
        assert best.scale == factor and best.outcome == "feasible"
        # Capacity/rate is 7/3. At grid point 5/2 the rounded offer is 8.
        if reason == "resolution":
            following = next(
                probe for probe in witness.history if probe.scale == Fraction(5, 2)
            )
            assert following.outcome == "infeasible"
            assert following.totals.reference_request_units == 8
            assert following.totals.delivered_units == 7
        else:
            assert len(witness.history) == 1 and best.totals.delivered_units == 5


@pytest.mark.parametrize(
    ("leaves", "spines", "rate", "limit", "factor"),
    [
        (8, 2, 500, Fraction(16, 5), Fraction(319, 100)),
        (16, 4, 2000, Fraction(16, 5), Fraction(319, 100)),
    ],
)
def test_all_to_all_fabric_uses_shared_end_cuts(leaves, spines, rate, limit, factor):
    names = [f"leaf{i}" for i in range(leaves)]
    spine_names = [f"spine{i}" for i in range(spines)]
    model = build_model(
        {
            "network": {
                "nodes": {name: {} for name in (*names, *spine_names)},
                "links": {
                    f"{leaf}-{spine}": {"ends": [leaf, spine], "capacity": 100}
                    for leaf in names
                    for spine in spine_names
                },
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {
                "mesh": {
                    "source": names,
                    "destination": names,
                    "mode": "pairwise",
                    "rate": rate,
                }
            },
            "questions": {
                "scale": {"type": "max_scale", "demands": "mesh", "resolution": 0.01}
            },
        }
    )
    request = ask(model, "scale")
    result = frontend.run(request, workers=1)
    assert attach(model, request, result).scalar == factor
    (native,) = result.native
    # The unrounded cut limit overloads the first source after splitting
    # the whole-unit remainder. On the preceding grid point, even rounding
    # up every pair's share on each spine leaves every direction in range.
    assert limit == Fraction(spines * 100 * leaves, rate)
    pairs = leaves * (leaves - 1)
    amount, remainder = divmod(ceil(rate * limit / result.q), pairs)
    assert (leaves - 1) * amount + min(leaves - 1, remainder) > spines * 100 / result.q
    largest_pair = ceil(Fraction(ceil(rate * factor / result.q), pairs))
    assert (leaves - 1) * ceil(Fraction(largest_pair, spines)) <= 100 / result.q
    assert native.bound == limit + Fraction(1, 100)
    assert len(native.history) <= 3
    assert {p.scale: p.outcome for p in native.history} == {
        native.bound: "infeasible",
        limit: "infeasible",
        factor: "feasible",
    }
    assert native.bound == result.studies[0].evidence[0].search.bound
    # Keep the adjacent infeasible probe while removing the one at the
    # bound. An adjacent probe alone does not establish this maximum.
    (evidence,) = result.studies[0].evidence
    proof = evidence.search
    short_history = tuple(
        replace(probe, index=i)
        for i, probe in enumerate(p for p in proof.history if p.scale <= limit)
    )
    best = next(probe.index for probe in short_history if probe.scale == factor)
    forged = replace(proof, history=short_history, best_probe=best)
    study = replace(result.studies[0], evidence=(replace(evidence, search=forged),))
    with pytest.raises(ValueError, match="was not shown not to fit"):
        attach(model, request, replace(result, studies=(study,)))


def _model_with_zero_offer_case(rate):
    return {
        "units": {"resolution": 1},
        "network": {
            "nodes": {"A": {}, "T": {}},
            "links": {"at": {"ends": ["A", "T"], "capacity": 6}},
        },
        "domains": {
            "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
        },
        "demands": {"d": {"source": "A", "destination": "T", "rate": rate}},
        "failures": {"end": {"nodes": "A"}},
        "questions": {
            "scale": {
                "type": "max_scale",
                "demands": "d",
                "resolution": 1,
                "failures": "end",
            }
        },
    }


def test_unbounded_failed_end_does_not_limit_the_healthy_grid():
    model = build_model(_model_with_zero_offer_case(2))
    request = ask(model, "scale")
    result = frontend.run(request, workers=1, evidence=True)
    (study,) = result.studies
    assert study.status == ("ok", "ok") and study.scale == (3, None)
    bounded, unbounded = (case.search for case in study.evidence)
    assert bounded.bound == 4 and bounded.stop_reason == "resolution"
    assert unbounded.stop_reason == "unbounded"
    assert unbounded.bound is unbounded.best_probe is None
    assert unbounded.history == ()
    answer = attach(model, request, result)
    assert answer.scalar == 3
    projected = project_answers(
        model,
        [answer],
        versions={"ngraph": ng.__version__, "netgraph-core": version("netgraph-core")},
    )
    healthy_case, down_case = projected["answers"][0]["result"]["studies"][0]["cases"]
    assert healthy_case["bound"] == 4 and healthy_case["scale"] == 3
    assert down_case["stop_reason"] == "unbounded"
    assert down_case["bound"] is down_case["scale"] is down_case["best_probe"] is None
    assert down_case["history"] == []


def test_all_unbounded_cases_need_a_written_upper_limit(tmp_path):
    doc = _model_with_zero_offer_case(0)
    path = tmp_path / "model.yaml"
    import netlab_model as nm

    path.write_text(nm.write_model(build_model(doc)))
    model = nm.read_model(path)
    request = ask(model, "scale")
    result = frontend.run(request, workers=1)
    (study,) = result.studies
    assert study.status == ("ok", "ok") and study.scale == (None, None)
    with pytest.raises(nm.Refused, match="up_to") as refused:
        attach(model, request, result)
    assert refused.value.refusals[0].rule == "invalid-question"
    assert refused.value.refusals[0].places[0].key_path == ("questions", "scale")

    doc["questions"]["scale"]["up_to"] = 2
    model = build_model(doc)
    request = ask(model, "scale")
    result = frontend.run(request, workers=1)
    assert attach(model, request, result).scalar == 2
    assert all(
        value.stop_reason == "up_to" and value.bound is None for value in result.native
    )


@pytest.mark.parametrize(
    "seed,indices",
    [(2027, (526,)), (3013, (521, 521)), (1015, (326,)), (1032, (142, 157, 130))],
)
def test_ecmp_failed_endpoints_no_longer_exhaust_the_search(seed, indices):
    # Seven node failures formerly reached 1024 probes. Keep the original
    # network and offers, and only the failing cases plus the intact network.
    model = read_model(Path(__file__).parent / "fixtures" / f"scale-{seed}.yaml")
    request = ask(model, "z")
    result = frontend.run(
        request, workers=1, evidence=True, outputs=ng.Outputs(loads=True)
    )
    attach(model, request, result)
    for search, index in zip(result.native[1:], indices, strict=True):
        assert search.failure is None
        assert search.scale == Fraction(index, 100)
        assert search.bound == Fraction(index + 1, 100)
        assert [(p.scale, p.outcome) for p in search.history] == [
            (search.bound, "infeasible"),
            (search.scale, "feasible"),
        ]
        assert search.best_probe == 1 and search.best.scale == search.scale
