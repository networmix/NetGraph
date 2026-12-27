"""The healthy placement subset and its supporting table fields."""

from fractions import Fraction

import pytest
from netlab_model import (
    BoundRefused,
    ForwardingFailure,
    Model,
    Refused,
    ask,
    attach,
    build_model,
)

from ngraph import Outputs
from ngraph.frontend import run


def scenario(
    question: dict[str, object], offer: dict[str, object], group: dict[str, object]
) -> dict[str, object]:
    return {
        "network": {
            "nodes": {"a": {}, "b": {}},
            "links": {"w": {"ends": ["a", "b"], "capacity": 10}},
        },
        "domains": {
            "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
        },
        "demands": {
            "set": {
                **group,
                "demands": {
                    "d": {"source": "a", "destination": "b", "rate": 2, **offer},
                },
            }
        },
        "questions": {"fit": {"type": "placement", "demands": "set", **question}},
    }


def test_max_loss_excludes_a_demand_excused_by_its_site_failure() -> None:
    model = build_model(
        {
            "network": {
                "nodes": {"s": {"nodes": {"a": {}}}, "t": {}},
                "links": {"at": {"ends": ["s/a", "t"], "capacity": 10}},
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "s/a", "destination": "t", "rate": 8}},
            "failures": {"cut": {"nodes": "s"}},
            "questions": {
                "q": {
                    "type": "placement",
                    "demands": "d",
                    "failures": "cut",
                    "max_loss": 0,
                }
            },
        }
    )
    request = ask(model, "q")
    answer = attach(model, request, run(request))
    assert answer.studies[0].value("excused", 1) == [8]
    assert answer.verdict == "held"
    assert answer.violating == ()


def test_max_utilization_checks_reverse_direction() -> None:
    model = build_model(
        {
            "network": {
                "nodes": {"a": {}, "z": {}},
                "links": {"az": {"ends": ["a", "z"], "capacity": 10}},
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "z", "destination": "a", "rate": 8}},
            "questions": {
                "q": {"type": "placement", "demands": "d", "max_utilization": 0.7}
            },
        }
    )
    request = ask(model, "q")
    answer = attach(model, request, run(request))
    assert answer.verdict == "violated"
    (violation,) = answer.violating
    assert (violation.study, violation.case) == (None, 0)


def _crossing_tunnels(
    *,
    keep: bool = False,
    partial: bool = False,
    draws: int | None = None,
    whole: bool = False,
) -> Model:
    nodes: dict[str, dict[str, object]] = {f"n{i}": {} for i in range(6)}
    links: dict[str, dict[str, object]] = {
        f"e{i}": {"ends": [f"n{left}", f"n{right}"], "capacity": capacity}
        for i, (left, right, capacity) in enumerate(
            (
                (0, 1, 1),
                (1, 2, 1000),
                (1, 5, 1000),
                (2, 3, 2),
                (3, 0, 1000),
                (3, 5, 1000),
                (4, 0, 1000),
                (4, 2, 1000),
            )
        )
    }
    question: dict[str, object] = {
        "type": "placement",
        "demands": "d",
        "max_loss": 100,
    }
    policy = {
        "admission": "none",
        "routing": "pinned",
        "routes": {
            "one": {"nodes": ["n4", "n0", "n1", "n2", "n3", "n5"], "weight": 1},
            "two": {"nodes": ["n4", "n2", "n3", "n0", "n1", "n5"], "weight": 2},
        },
    }
    document: dict[str, object] = {
        "units": {"resolution": 1},
        "network": {"nodes": nodes, "links": links},
        "domains": {"net": {"nodes": "**", "forwarding": policy}},
        "demands": {"d": {"source": "n4", "destination": "n5", "rate": 3}},
        "questions": {"fit": question},
    }
    if keep:
        question["forwarding"] = {"from": "source"}
        document["questions"]["source"] = {"type": "placement", "demands": "d"}
    if partial:
        # Two live circuits avoid the cycle. The cut restores the one-unit bottleneck.
        document["physical"] = {
            "A": {},
            "B": {},
            "first": {"ends": ["A", "B"]},
            "second": {"ends": ["A", "B"]},
        }
        nodes["n0"]["location"] = "A"
        nodes["n1"]["location"] = "B"
        links["e0"].update(capacity=2, via={"first": 1, "second": 1})
        document["failures"] = {
            "cut": {"physical": ["first", "second"], "any": "all"}
            if whole
            else {"physical": "first"}
        }
        question["failures"] = "cut"
    if draws is not None:
        question.update(iterations=draws, seed=0)
    return build_model(document)


NOT_SETTLED = (
    "capacity sharing did not settle at priority 0 on links e0 (n0, n1) from n0, e3 (n2, n3) from "
    "n2. What each of them loses depends on the others, and the rounds of the loss rule alternate "
    "between states. Try another `resolution`"
)


def test_forwarding_failure_has_no_amounts_and_refuses_a_bound() -> None:
    model = _crossing_tunnels(partial=True)
    request = ask(model, "fit")
    result = run(request, outputs=Outputs(residual=True, min_cut=True))
    (raw,) = result.studies
    assert raw.status == ("ok", "failed")
    failure = ForwardingFailure("loss_iteration", NOT_SETTLED)
    assert raw.case_outputs.failures == {1: failure}
    assert raw.case_outputs.read("residual", 1) == failure
    assert raw.case_outputs.read("min_cut", 1) == failure
    assert raw.case_outputs.read("edge_reservations", 1) is None
    assert not raw.offered[1].any() and not raw.delivered[1].any()
    with pytest.raises(BoundRefused, match="did not settle at priority 0") as refused:
        attach(model, request, result)
    from pickle import dumps, loads

    assert refused.value.studies
    detached = loads(dumps(refused.value))
    assert type(detached) is BoundRefused and str(detached) == str(refused.value)
    assert not detached.studies


def test_failed_healthy_forwarding_cannot_supply_programs_for_replay() -> None:
    request = ask(_crossing_tunnels(keep=True), "fit")
    (study,) = run(request).studies
    assert study.status == ("failed",)
    assert study.case_outputs.failures == {
        0: ForwardingFailure(
            "loss_iteration",
            NOT_SETTLED,
            True,
        ),
    }


@pytest.mark.parametrize("keep", [False, True])
def test_drawn_capacity_change_is_checked_after_sampling(keep: bool) -> None:
    zero = ask(_crossing_tunnels(keep=keep, partial=True, draws=0), "fit")
    assert zero.studies[0].cases.occurrences == (0,)
    assert run(zero).studies[0].status == ("ok",)
    sampled = ask(_crossing_tunnels(keep=keep, partial=True, draws=1), "fit")
    assert len(sampled.studies[0].cases.circuits[1]) == 1
    assert run(sampled).studies[0].status == ("ok", "failed")
    whole = ask(_crossing_tunnels(keep=keep, partial=True, whole=True, draws=1), "fit")
    assert whole.studies[0].cases.circuits == ((), ())
    if keep:
        with pytest.raises(Refused, match="node n4 switches over") as refused:
            run(whole)
        assert refused.value.refusals[0].rule == "missing-fact"
    else:
        assert len(run(whole).studies[0].status) == 2


@pytest.mark.parametrize("tagged", ("demand", "set"))
def test_placement_reads_a_tag_written_by_rule(tagged: str) -> None:
    tag = {"attrs.class": "gold"}
    if tagged == "demand":
        selector = {"demands": "**", "match": {"source": "a"}}
        question: dict[str, object] = {"demands": {"match": {"attrs.class": "gold"}}}
        address = "set/d"
    else:
        selector = {"demands": "set"}
        question = {}
        address = "set"
    model = build_model(
        {**scenario(question, {}, {}), "rules": [{**selector, "set": tag}]}
    )
    assert model.demands.column("attrs.class").decode(
        model.demands.rows([address])
    ) == ["gold"]
    request = ask(model, "fit")
    assert model.demands.address(request.demands.rows) == ["set/d"]
    assert attach(model, request, run(request)).studies[0].value("delivered", 0) == [2]


def test_placement_reads_a_question_tag_written_by_rule() -> None:
    model = build_model(
        {
            **scenario({}, {"rate": 5}, {}),
            "rules": [{"questions": "fit", "set": {"attrs.owner": "planning"}}],
        }
    )
    assert model.questions.column("attrs.owner").decode(
        model.questions.rows(["fit"])
    ) == ["planning"]
    request = ask(model, "fit")
    assert attach(model, request, run(request)).studies[0].value("delivered", 0) == [5]


@pytest.mark.parametrize(("rate", "expected"), [(4, 2), (3, Fraction(3, 2))])
def test_study_account_returns_whole_amounts_as_integers(
    rate: int, expected: int | Fraction
) -> None:
    model = build_model(scenario({}, {"rate": rate, "scale": 0.5}, {}))
    request = ask(model, "fit")
    study = attach(model, request, run(request)).studies[0]
    for account in ("declared", "resolved"):
        (value,) = study.account(account)
        assert type(value) is type(expected) and value == expected
    (discarded,) = study.account("discarded")
    assert type(discarded) is int and discarded == 0


@pytest.mark.parametrize("pooled", [False, True])
def test_uncontrolled_placement_knows_the_literal_scale(pooled: bool) -> None:
    question = {
        "type": "placement",
        "demands": "d",
    }
    doc: dict[str, object] = {
        "network": {
            "nodes": {"s1": {}, "s2": {}, "t": {}},
            "links": {
                "first": {"ends": ["s1", "t"], "capacity": 10},
                "second": {"ends": ["s2", "t"], "capacity": 10},
            },
        },
        "domains": {
            "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
        },
        "demands": {
            "d": {
                "source": ["s1", "s2"],
                "destination": "t",
                "rate": 12,
                "mode": "combine",
            }
        },
    }
    if pooled:
        doc["domains"]["net"]["meshes"] = {
            "m": {
                "routing": "centralized_te",
                "demands": "d",
                "count": 16,
                "admission": "none",
            }
        }
    doc["domains"]["net"]["forwarding"]["admission"] = "none"
    model = build_model({**doc, "questions": {"fit": {**question, "scale": 1.25}}})
    request = ask(model, "fit")
    study = attach(model, request, run(request)).studies[0]
    assert study.value("offered", 0) == [15]
    assert study.value("delivered", 0) == [15]

    if pooled:
        bad = build_model(
            {
                **doc,
                "questions": {
                    "fit": {**question, "scale": "limit"},
                    "limit": {"type": "max_scale", "resolution": 0.01, "demands": "d"},
                },
            }
        )
        from dataclasses import replace

        known = attach(model, request, run(request))
        with pytest.raises(Refused) as refused:
            ask(bad, "fit", answers={"limit": replace(known, scalar=Fraction(1))})
        assert any(
            issue.rule in {"not-implemented", "invalid-question"}
            for issue in refused.value.refusals
        )


def test_explicit_priority_selector_does_not_match_an_implicit_zero():
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"a": {}, "b": {}},
                "links": {"ab": {"ends": ["a", "b"], "capacity": 10}},
            },
            "domains": {
                "net": {
                    "nodes": "**",
                    "forwarding": {"routing": "shortest_paths"},
                    "meshes": {
                        "gold": {
                            "demands": {"match": {"priority": 0}},
                            "routing": "centralized_te",
                            "count": 1,
                        }
                    },
                }
            },
            "demands": {
                "explicit": {
                    "source": "a",
                    "destination": "b",
                    "rate": 3,
                    "priority": 0,
                },
                "implicit": {"source": "a", "destination": "b", "rate": 3},
            },
            "questions": {
                "declared": {"type": "placement", "demands": "explicit"},
                "implicit": {"type": "placement", "demands": "implicit"},
            },
        }
    )
    explicit = ask(model, "declared")
    implicit = ask(model, "implicit")
    assert explicit.forwarding_models[0].mesh == "gold"
    assert implicit.forwarding_models[0].mesh is None
    assert run(explicit).native.priorities == (0,)
    assert run(implicit).native.priorities == (0,)


def test_draw_with_zero_occurrences_still_checks_the_base_bound():
    doc = scenario(
        {"max_loss": 2, "failures": "cut", "iterations": 0, "seed": 0}, {"rate": 8}, {}
    )
    doc["units"] = {"resolution": 1}
    doc["network"]["links"]["w"]["capacity"] = 5
    doc["failures"] = {"cut": {"links": "w"}}
    model = build_model(doc)
    request = ask(model, "fit")
    answer = attach(model, request, run(request))
    assert request.studies[0].cases.occurrences == (0,)
    assert answer.verdict == "violated"
    (violation,) = answer.violating
    assert (violation.study, violation.case, violation.value, violation.limit) == (
        "cut",
        0,
        3,
        2,
    )
