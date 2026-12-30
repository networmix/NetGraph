"""Delivered path costs through the model request and attachment APIs."""

import netlab_model as nm
import pytest
from netlab_model import DeliveredByPathCost

from ngraph import Outputs, frontend
from tests.prepared import prepare_request

TE = {
    "routing": "centralized_te",
    "admission": "controlled",
    "source_allocation": "optimized",
}
ECMP = {"routing": "shortest_paths", "allocation": "equal"}
PATH_COSTS = Outputs(cost_distribution=True)


def document(links, demands, forwarding):
    return {
        "units": {"resolution": 1},
        "network": {
            "nodes": {n: {} for a, b, _, _ in links.values() for n in (a, b)},
            "links": {
                name: {"ends": [a, b], "capacity": cap, "metric": metric}
                for name, (a, b, cap, metric) in links.items()
            },
        },
        "domains": {"net": {"nodes": "**", "forwarding": forwarding}},
        "demands": {
            name: {"source": a, "destination": b, "rate": rate}
            for name, (a, b, rate) in demands.items()
        },
        "questions": {"placed": {"type": "placement", "demands": "**"}},
    }


def crossed():
    return document(
        {
            "sa": ("S", "A", 1, 1),
            "ab": ("A", "B", 1, 1),
            "bt": ("B", "T", 1, 1),
            "sb": ("S", "B", 1, 4),
            "at": ("A", "T", 1, 4),
        },
        {"d": ("S", "T", 2)},
        TE,
    )


def cost_diamond():
    doc = document(
        {
            "ab": ("A", "B", 11, 1),
            "bd": ("B", "D", "$bd-cap", 1),
            "ac": ("A", "C", 11, 2),
            "cd": ("C", "D", 11, 2),
        },
        {"d": ("A", "D", 20)},
        TE,
    )
    doc["vars"] = {"bd-cap": 5}
    return doc


def shared_ecmp():
    return document(
        {
            "sa": ("S", "A", 6, 1),
            "at": ("A", "T", 6, 1),
            "sb": ("S", "B", 6, 1),
            "bt": ("B", "T", 6, 1),
        },
        {"x": ("S", "T", 12), "y": ("S", "T", 12)},
        {**ECMP, "admission": "none"},
    )


def recorded_and_ecmp():
    doc = document(
        {
            "sa": ("S", "A", 10, 1),
            "at": ("A", "T", 10, 1),
            "sb": ("S", "B", 10, 1),
            "bt": ("B", "T", 10, 3),
        },
        {"d": ("S", "T", 10)},
        ECMP,
    )
    doc["failures"] = {"cut": {"links": "bt"}}
    base = {key: value for key, value in doc.items() if key != "questions"}
    doc["questions"]["replayed"] = {
        "type": "placement",
        "demands": "d",
        "forwarding": {"table": "installed"},
        "failures": "cut",
    }
    doc["results"] = {
        "installed": {
            "model": {
                "producer": "fixture",
                "digest": nm.view_digest(nm.build_model(base)),
            },
            "forwarding": [
                {
                    "node": node,
                    "domain": "net",
                    "destination": "T",
                    "next_hops": [{"link": wire} for wire in wires],
                }
                for node, wires in (("S", ("sa", "sb")), ("A", ("at",)), ("B", ("bt",)))
            ]
            + [{"node": "T", "domain": "net", "destination": "T", "action": "receive"}],
        }
    }
    return doc


def study_of(doc, question="placed", *, outputs=PATH_COSTS):
    model = nm.build_model(doc)
    request = nm.ask(model, question)
    result = frontend.run(request, workers=1, outputs=outputs)
    (study,) = nm.attach(model, request, result).studies
    return study


def assert_path_bins(study, case, delivered, histograms):
    assert study.leaf_value("delivered", case) == delivered
    assert_bins(study, case, delivered, histograms)


def assert_bins(study, case, delivered, histograms):
    rows = study.output("cost_distribution", case)
    assert rows is not None, "requested path-cost histogram is absent"
    reports = tuple(row.value for row in rows)
    assert len(reports) == len(delivered) == len(histograms)
    for report, total, expected in zip(reports, delivered, histograms, strict=True):
        assert isinstance(report, nm.DeliveredByPathCost)
        assert report.cost_domain == "physical_network"
        assert tuple(
            (bin_.cost, bin_.physical_path_cost, bin_.delivered_units)
            for bin_ in report.bins
        ) == tuple((cost, cost, units) for cost, units in expected)
        assert sum(bin_.delivered_units for bin_ in report.bins) == total


def test_crossed_reads_final_paths_not_marginal_steps():
    assert_path_bins(study_of(crossed()), 0, [2], (((5, 2),),))


def test_cost_diamond_is_a_path_histogram_even_when_the_steps_coincide():
    assert_path_bins(study_of(cost_diamond()), 0, [16], (((2, 5), (4, 11)),))


def test_equal_cost_paths_share_one_bin_per_demand_after_contention():
    assert_path_bins(study_of(shared_ecmp()), 0, [6, 6], (((2, 6),), ((2, 6),)))


def test_pinned_paths_count_what_survives_shared_link_contention():
    doc = document(
        {"cheap": ("S", "T", 2, 2), "dear": ("S", "T", 2, 5)},
        {"x": ("S", "T", 4), "y": ("S", "T", 4)},
        {
            "routing": "pinned",
            "admission": "none",
            "routes": {
                "cheap": {"head": "S", "links": ["cheap"]},
                "dear": {"head": "S", "links": ["dear"]},
            },
        },
    )
    # Each demand sends two units down each wire. The two-unit wire budget
    # passes one unit per contender on each wire, not the setup's two.
    assert_path_bins(study_of(doc), 0, [2, 2], (((2, 1), (5, 1)),) * 2)


def test_expanded_demand_costs_follow_leaf_coordinates():
    doc = document(
        {"st": ("S", "T", 10, 2), "ut": ("U", "T", 10, 5)},
        {"d": ("S", "T", 6)},
        ECMP,
    )
    doc["demands"]["d"].update(source=["S", "U"], mode="pairwise")
    study = study_of(doc)
    assert_path_bins(study, 0, [3, 3], (((2, 3),), ((5, 3),)))
    assert [
        (row.position, row.expansion) for row in study.output("cost_distribution", 0)
    ] == [
        (0, 0),
        (0, 1),
    ]


@pytest.mark.parametrize("kind", ["placement", "max_scale"])
def test_refusal_names_the_study_case_and_expansion_across_batches(kind, monkeypatch):
    from ngraph.frontend import _placement_reader

    doc = document(
        {
            "np": ("N", "P", 10, 1),
            "nr": ("N", "R", 10, 1),
            "pt": ("P", "T", 10, 1),
            "pq": ("P", "Q", 10, 3),
            "qt": ("Q", "T", 10, 3),
            "rt": ("R", "T", 10, 1),
            "safe": ("N", "T", 10, 1),
            "uv": ("U", "V", 10, 1),
        },
        {"a": ("U", "V", 4), "d": ("N", "T", 12)},
        ECMP,
    )
    doc["demands"]["d"].update(source=["N", "Q", "R"], mode="pairwise")
    doc["domains"]["net"]["drain"] = {"soft": "last_resort", "hard": "exclude"}
    doc["maintenance"] = {
        "work": {
            "select": {"links": ["np", "nr", "pt"]},
            "phases": [{"drain": "soft"}],
        },
    }
    doc["failures"] = {"cut": {"links": ["safe", "nr"], "any": 1}}
    doc["questions"]["placed"].update(type=kind, maintenance=["work"], failures=["cut"])
    if kind == "max_scale":
        doc["questions"]["placed"].update(resolution=1, up_to=1)
    model = nm.build_model(doc)
    request = nm.ask(model, "placed")
    roster = prepare_request(request).rosters["placed"]
    assert [row.demand for row in roster.leaves] == ["a", "d", "d", "d"]
    # With all three soft drains, cutting the direct wire leaves N's
    # branches through P and R. Their installed walks cost 7 and 2.
    # The earlier case cuts nr instead and keeps the direct wire.
    assert nm.cause_labels(model, request.studies[7].cases.causes[2]) == (
        ("cut", "safe"),
    )
    answer = nm.attach(model, request, frontend.run(request, workers=1))
    if kind == "placement":
        assert answer.studies[7].leaf_value("delivered", 2) == [4, 4, 4, 4]
        mixed = next(
            leaf
            for leaf in answer.studies[7].leaves
            if tuple(model.nodes.address(leaf.source)) == ("N",)
        )
        assert (mixed.demand, mixed.expansion) == (1, 0)
    else:
        assert answer.studies[7].value("scale", 2) == 1
    monkeypatch.setattr(_placement_reader, "_PLACEMENT_CHUNK", 1)
    with pytest.raises(nm.Refused) as failure:
        frontend.run(request, workers=1, outputs=PATH_COSTS)
    (issue,) = failure.value.refusals
    assert issue.places[0].key_path == ("questions", "placed")
    assert issue.message == (
        "question 'placed', study 7, case 2: demand 'd[0]': shortest-path DAG does not give one actual "
        "cost per delivering source, got True (down 'safe' in failure 'cut')"
    )


def test_computed_ecmp_and_recorded_table_refusal():
    doc = recorded_and_ecmp()
    assert_path_bins(study_of(doc), 0, [10], (((2, 10),),))
    replay = study_of(doc, "replayed", outputs=Outputs())
    assert replay.leaf_value("delivered", 0) == [10]
    assert replay.leaf_value("delivered", 1) == [5]
    assert replay.output("cost_distribution", 0) is None
    with pytest.raises(nm.Refused) as failure:
        study_of(doc, "replayed")
    (issue,) = failure.value.refusals
    assert issue.rule == "engine-refused"
    assert (
        issue.message
        == "recorded-table replay does not expose final path attribution, got True"
    )
    assert issue.places[0].key_path == ("questions", "replayed", "forwarding", "table")


def test_path_costs_at_the_best_scale():
    doc = cost_diamond()
    doc["questions"]["placed"].update(type="max_scale", resolution=0.25, up_to=0.75)
    model = nm.build_model(doc)
    request = nm.ask(model, "placed")
    result = frontend.run(request, workers=1, outputs=PATH_COSTS)
    answer = nm.attach(model, request, result)
    assert answer.scalar == 0.75
    (scale,) = answer.native
    assert scale.best.delivered.tolist() == [[15]]
    report = scale.best.outputs.cost_distribution[0, 0]
    assert isinstance(report, DeliveredByPathCost)
    assert [(b.cost, b.physical_path_cost, b.delivered_units) for b in report.bins] == [
        (2, 2, 5),
        (4, 4, 10),
    ]
    (study,) = answer.studies
    assert_bins(study, 0, [15], (((2, 5), (4, 10)),))
    (row,) = study.output("cost_distribution", 0)
    assert (row.position, row.expansion) == (0, 0)


def test_path_distribution_is_empty_for_zero_offer_and_masked_paths():
    doc = crossed()
    doc["demands"]["zero"] = {"source": "S", "destination": "T", "rate": 0}
    doc["failures"] = {"cut": {"nodes": ["A", "B"], "any": "all"}}
    doc["questions"]["placed"]["failures"] = "cut"
    study = study_of(doc)
    assert_path_bins(study, 0, [2, 0], (((5, 2),), ()))
    assert_path_bins(study, 1, [0, 0], ((), ()))
