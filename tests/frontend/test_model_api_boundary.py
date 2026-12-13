"""The model owns analysis requests and the shared readings."""

from fractions import Fraction
from importlib.util import find_spec

import netlab_model as nm
import pytest

import ngraph as ng
from ngraph import frontend
from tests.frontend.test_recorded_path_attribution import _recorded_request


@pytest.mark.parametrize("evidence", [False, True])
@pytest.mark.parametrize(
    "flag",
    [
        name
        for name in ng.Outputs.__dataclass_fields__
        if name
        not in {
            "edge_flows",
            "loads",
            "delay_distribution",
            "cost_distribution",
            "reference_cost",
        }
    ],
)
def test_recorded_table_refuses_unavailable_outputs(flag, evidence):
    request = _recorded_request(6, 6, {"x": 2})
    with pytest.raises(ng.InputError) as found:
        frontend.run(request, outputs=ng.Outputs(**{flag: True}), evidence=evidence)
    assert found.value.path == ("outputs", flag)


def _model():
    return nm.build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"A": {}, "B": {}},
                "links": {"ab": {"ends": ["A", "B"], "capacity": 6, "metric": 1}},
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"traffic": {"source": "A", "destination": "B", "rate": 2}},
            "questions": {
                "base": {"type": "placement", "demands": "traffic"},
                "scale": {
                    "type": "max_scale",
                    "resolution": 0.01,
                    "demands": "traffic",
                },
                "flow": {"type": "max_flow", "source": "A", "destination": "B"},
            },
        }
    )


def test_model_max_flow_is_the_full_capacity():
    model = _model()
    request = nm.ask(model, "flow")
    result = frontend.run(request, workers=1)
    assert nm.attach(model, request, result).studies[0].value("flow", 0) == [6]
    for name in (
        "CapacityQuery",
        "PathQuery",
        "SensitivityQuery",
        "PlacementQuery",
        "MaxScaleQuery",
        "prepare",
        "bind",
        "network_stats",
    ):
        assert not hasattr(ng, name), name
    assert not hasattr(frontend, "prepare")
    assert not hasattr(ng.Forwarding, "run")
    assert not hasattr(ng, "Roster")


def test_removed_calculation_modules_and_methods_are_absent():
    from ngraph.analysis import max_scale, preparation

    for name in ("paths", "sensitivity", "network_stats"):
        assert find_spec(f"ngraph.analysis.{name}") is None
    for name in ("prepare", "bind", "Query"):
        assert not hasattr(preparation, name)
    assert not hasattr(max_scale.MaxScaleQuery, "run")


def test_retired_result_records_are_absent():
    from ngraph import results

    for name in ("BuildGraphResult", "PlacementRow", "AnalysisResult", "ProbeTotals"):
        assert not hasattr(ng, name)
        assert not hasattr(results, name)
    for name in ("CaseResult", "CaseState", "FailureCase", "OutputSelection"):
        assert not hasattr(ng, name)
    assert ng.PlacementAnalysis is not None


def test_cost_histogram_is_shared_with_the_model():
    model = _model()
    request = nm.ask(model, "base")
    result = frontend.run(
        request,
        outputs=ng.Outputs(cost_distribution=True, residual=True),
        workers=1,
        evidence=True,
    )
    value = result.native.outputs.cost_distribution[0, 0]
    assert value == nm.DeliveredByPathCost(
        "physical_network", (nm.PathCostBin(1, 1, 2),)
    )
    assert result.native.outputs.residual.links[0, 0, 0, 0] == 4
    answer = nm.attach(model, request, result)
    (row,) = answer.studies[0].output("cost_distribution", 0)
    assert row.value is value
    document = nm.project_answers(
        model, [answer], versions={"ngraph": ng.__version__, "netgraph-core": "test"}
    )
    case = document["answers"][0]["result"]["studies"][0]["cases"][0]
    assert case["rows"][0]["cost_distribution"] == {
        "kind": "delivered_by_path_cost",
        "cost_domain": "physical_network",
        "bins": [{"cost": 1, "physical_path_cost": 1, "delivered_units": 2}],
    }


def test_native_and_attached_tunnel_readings_share_entry_and_drop_meanings():
    model = _model()
    request = nm.ask(model, "flow")
    result = frontend.run(request, outputs=ng.Outputs(by_tunnel=True), workers=2)
    assert result.native.admission == ("controlled",)
    (native,) = result.native.outputs.by_tunnel[0, 0]
    (row,) = nm.attach(model, request, result).studies[0].output("by_tunnel", 0)
    (attached,) = row.value
    assert (
        (
            native.entry_id,
            native.status,
            native.assigned,
            native.delivered,
            native.total_edge_drops,
        )
        == (
            attached.entry_id,
            attached.status,
            attached.assigned,
            attached.delivered,
            attached.total_edge_drops,
        )
        == (0, "up", 6, 6, 0)
    )


def test_capacity_workers_are_reported():
    model = _model()
    request = nm.ask(model, "flow")
    computed = frontend.run(
        request, outputs=ng.Outputs(forwarding=True), workers=2
    ).native
    (forwarding,) = computed.outputs.forwarding
    assert computed.workers == 2
    assert computed.delivered.tolist() == [[6]]
    assert len(forwarding.programs) == 1
    assert (
        not hasattr(forwarding, "_run") or type(forwarding)._run is ng.Forwarding._run
    )
    assert find_spec("ngraph.analysis.metadata") is None


def test_scale_probe_totals_are_shared_with_evidence():
    model = _model()
    request = nm.ask(model, "scale")
    result = frontend.run(request, workers=1, evidence=True)
    case = result.native[0]
    probe = case.history[case.best_probe]
    evidence = result.studies[0].evidence[0].search.history[case.best_probe]
    assert probe.totals == nm.PlacementTotals(6, 6, 0, 0, 0, 0, Fraction(1), True)
    assert evidence.totals is probe.totals


def test_cost_ceiling_status_agrees_in_native_and_model_tunnel_readings():
    model = nm.build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"A": {}, "B": {}, "C": {}},
                "links": {
                    "ab": {"ends": ["A", "B"], "capacity": 1, "metric": 5},
                    "ac": {"ends": ["A", "C"], "capacity": 1, "metric": 3},
                    "cb": {"ends": ["C", "B"], "capacity": 1, "metric": 3},
                },
            },
            "domains": {
                "net": {
                    "nodes": "**",
                    "meshes": {
                        "m": {
                            "demands": "traffic",
                            "count": 2,
                            "routing": "distributed_te",
                            "max_stretch": 1.19,
                        },
                    },
                }
            },
            "demands": {"traffic": {"source": "A", "destination": "B", "rate": 2}},
            "questions": {"place": {"type": "placement", "demands": "traffic"}},
        }
    )
    request = nm.ask(model, "place")
    result = frontend.run(request, outputs=ng.Outputs(by_tunnel=True), workers=1)
    (row,) = nm.attach(model, request, result).studies[0].output("by_tunnel", 0)
    # 5 × 1.19 = 5.95. The cost-5 tunnel carries one unit and the
    # cost-6 tunnel is refused by the bound even though it has capacity.
    for readings in (result.native.outputs.by_tunnel[0, 0], row.value):
        assert [(r.entry_id, r.status, r.delivered) for r in readings] == [
            (0, "up", 1),
            (1, "bound_exceeded", 0),
        ]


def test_reference_cost_uses_healthy_capacity_transit_and_each_leafs_exclusions():
    model = nm.build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {name: {} for name in "ABCDEF"},
                "links": {
                    name: {
                        "ends": list(name.upper()),
                        "capacity": capacity,
                        "metric": metric,
                    }
                    for name, capacity, metric in (
                        ("ab", 4, 1),
                        ("bd", 4, 1),
                        ("ac", 4, 2),
                        ("cd", 4, 3),
                        ("ae", 4, 3),
                        ("ed", 4, 4),
                        ("ad", {"A": 0, "D": 4}, 1),
                    )
                },
            },
            "domains": {
                "inside": {
                    "nodes": ["A", "C", "D", "E", "F"],
                    "forwarding": {"routing": "shortest_paths"},
                },
                "barred": {"nodes": ["B"], "transit": False},
            },
            "demands": {
                "ordinary": {"source": "A", "destination": "D", "rate": 1},
                "excluded": {
                    "source": "A",
                    "destination": "D",
                    "rate": 1,
                    "exclude": "ac",
                },
                "unreachable": {"source": "A", "destination": "F", "rate": 1},
            },
            "failures": {"cut": {"links": "ac"}},
            "questions": {
                "place": {"type": "placement", "demands": "**", "failures": "cut"}
            },
        }
    )
    request = nm.ask(model, "place")
    assert frontend.run(request, workers=1).native.reference_cost is None
    for evidence in (False, True):
        result = frontend.run(
            request,
            workers=1,
            outputs=ng.Outputs(reference_cost=True, cost_distribution=True),
            evidence=evidence,
        )
        answer = nm.attach(model, request, result)
        native = answer.native
        # The cost-1 direction has zero capacity. B bars transit on the
        # cost-2 path. Via C costs 5, via E costs 7, and F is disconnected.
        assert dict(
            zip(
                (row.demand for row in native.rows),
                native.reference_cost,
                strict=True,
            )
        ) == {"ordinary": 5, "excluded": 7, "unreachable": None}
        study = answer.studies[0]
        rows = study.output("cost_distribution", 1)
        assert [bin.physical_path_cost for row in rows for bin in row.value.bins] == [
            7,
            7,
        ]


@pytest.mark.parametrize("kind", ["flow", "scale", "recorded"])
def test_reference_cost_requires_a_computed_placement(kind):
    request = (
        _recorded_request(6, 6, {"x": 2})
        if kind == "recorded"
        else nm.ask(_model(), kind)
    )
    with pytest.raises(ng.InputError) as found:
        frontend.run(request, outputs=ng.Outputs(reference_cost=True), workers=1)
    assert found.value.path == ("outputs", "reference_cost")


def test_capacity_sum_refusal_points_to_the_authored_resolution():
    doc = {
        "units": {"resolution": 1},
        "network": {
            "nodes": {"A": {}, "B": {}},
            "links": {
                f"p{i}": {"ends": ["A", "B"], "capacity": 2**60, "metric": 1}
                for i in range(4)
            },
        },
        "questions": {"flow": {"type": "max_flow", "source": "A", "destination": "B"}},
    }
    model = nm.build_model(doc)
    with pytest.raises(nm.Refused) as found:
        frontend.run(nm.ask(model, "flow"), workers=1)
    (refusal,) = found.value.refusals
    assert refusal.places[0].key_path == ("questions", "flow")
    assert "choose a coarser units.resolution" in refusal.message
    doc["units"]["resolution"] = 4
    model = nm.build_model(doc)
    request = nm.ask(model, "flow")
    result = frontend.run(request, workers=1)
    assert result.q == 4 and result.native.delivered.tolist() == [[2**60]]


def test_reference_cost_uses_physical_sources_for_a_pool():
    model = nm.build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {name: {} for name in ("A", "B", "T")},
                "links": {
                    "at": {"ends": ["A", "T"], "capacity": 4, "metric": 7},
                    "bt": {"ends": ["B", "T"], "capacity": 4, "metric": 2},
                },
            },
            "domains": {
                "net": {
                    "nodes": "**",
                    "meshes": {
                        "m": {
                            "demands": "d",
                            "routing": "centralized_te",
                            "source_allocation": "optimized",
                            "count": 1,
                        },
                    },
                }
            },
            "demands": {
                "d": {
                    "source": ["A", "B"],
                    "destination": "T",
                    "mode": "combine",
                    "rate": 2,
                }
            },
            "questions": {"place": {"type": "placement", "demands": "d"}},
        }
    )
    request = nm.ask(model, "place")
    result = frontend.run(request, outputs=ng.Outputs(reference_cost=True), workers=1)
    # The first source A costs 7, while B costs 2. Pool attachments add no cost.
    assert result.native.ingress
    assert result.native.rows[0].flow.sources == (0, 1)
    assert result.native.reference_cost == (2,)


def test_unestablished_grid_limit_gives_one_located_failure(tmp_path, monkeypatch):
    from ngraph.analysis import max_scale

    doc = nm.model_document(_model())
    doc["questions"]["scale"] = {
        "type": "max_scale",
        "demands": "traffic",
        "resolution": 1,
    }
    path = tmp_path / "model.yaml"
    path.write_text(nm.write_model(nm.build_model(doc)))
    model = nm.read_model(path)
    request = nm.ask(model, "scale")
    # Demand 2 first exceeds capacity 6 at scale 4. One probe cannot
    # establish whether the next lower candidate fits.
    monkeypatch.setattr(max_scale, "_MAX_PROBES", 1)
    result = frontend.run(request, workers=1, evidence=True)
    (study,) = result.studies
    assert study.status == ("failed",)
    assert study.scale == (None,)
    assert study.case_outputs.failures == {
        0: nm.ForwardingFailure(
            "search",
            "maximum scale was not established on the declared grid",
        )
    }
    with pytest.raises(nm.BoundRefused) as refused:
        nm.attach(model, request, result)
    (issue,) = refused.value.refusals
    assert issue.rule == "engine-refused"
    assert "up_to" in issue.message and "coarser resolution" in issue.message
    assert issue.places[0].key_path == ("questions", "scale")
