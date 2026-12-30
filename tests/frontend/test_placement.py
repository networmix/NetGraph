from __future__ import annotations

import re
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest
import yaml
from netlab_model import (
    Absent,
    DenseOutput,
    DenseReading,
    DirectedEdge,
    Index,
    MinCut,
    Model,
    OutputRow,
    OutputUnavailable,
    Place,
    Refused,
    Request,
    Result,
    ask,
    attach,
    build_model,
    cause_labels,
    read_model,
    select,
    write_model,
)

from ngraph import Outputs, frontend
from ngraph.frontend import run
from tests.frontend._composition_inputs import compose_files
from tests.frontend.readings import from_a, loads_by_end
from tests.prepared import prepare_request as prepare

EXAMPLE = Path(__file__).parent / "fixtures" / "three_node.yaml"
AMOUNTS = ("offered", "delivered", "lost_capacity", "lost_path", "excused")


@pytest.mark.parametrize(
    ("rate", "demand_scale", "question_scale", "expected"),
    [(12, 1, 1.25, 15), (12, 2, 1.25, 30), (0.145, 2, 50, 15), (100, 1, 0.145, 15)],
)
def test_literal_question_scale_reaches_the_exact_placement(
    rate: float, demand_scale: int, question_scale: float, expected: int
) -> None:
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"s": {}, "t": {}},
                "links": {"st": {"ends": ["s", "t"], "capacity": 40}},
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {
                "d": {
                    "source": "s",
                    "destination": "t",
                    "rate": rate,
                    "scale": demand_scale,
                }
            },
            "questions": {
                "fit": {"type": "placement", "demands": "d", "scale": question_scale}
            },
        }
    )
    request = ask(model, "fit")
    (study,) = attach(model, request, run(request)).studies
    assert study.value("offered", 0) == [expected]
    assert study.value("delivered", 0) == [expected]


def test_frontend_dense_output_reuses_the_immutable_publication() -> None:
    published = np.frombuffer(np.array([0, 3]).tobytes(), np.int64).reshape(1, 2, 1)
    output = DenseOutput(published, (0,), (7,))
    assert output.values is published
    reading = output.at(0)
    assert isinstance(reading, DenseReading) and reading.link(7) == (0, 3)
    with pytest.raises(ValueError):
        output.values.setflags(write=True)


@pytest.mark.parametrize(
    "preset",
    [
        "SHORTEST_PATHS_ECMP",
        "SHORTEST_PATHS_ECMP_LOSSY",
        "TE_ECMP_16_LSP",
        "TE_MAXFLOW_UNLIM",
    ],
)
def test_repair_loses_traffic_for_want_of_a_path_when_every_route_fails(
    preset: str,
) -> None:
    doc = {
        "network": {
            "nodes": {"a": {}, "b": {}, "c": {}},
            "links": {
                "ab": {"ends": ["a", "b"], "capacity": 100, "metric": 1},
                "bc": {"ends": ["b", "c"], "capacity": 100, "metric": 1},
                "ac": {"ends": ["a", "c"], "capacity": 4, "metric": 3},
            },
        },
        "domains": {
            "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
        },
        "demands": {"d": {"source": "a", "destination": "c", "rate": 10}},
        "failures": {"cut": {"links": "ab"}},
        "questions": {
            "q": {
                "type": "placement",
                "demands": "d",
                "failures": "cut",
            }
        },
    }
    forwarding = {
        "SHORTEST_PATHS_ECMP": {"routing": "shortest_paths"},
        "SHORTEST_PATHS_ECMP_LOSSY": {"routing": "shortest_paths", "admission": "none"},
        "TE_MAXFLOW_UNLIM": {"routing": "centralized_te"},
    }
    domain = doc["domains"]["net"]
    if preset == "TE_ECMP_16_LSP":
        domain["meshes"] = {
            "m": {
                "routing": "centralized_te",
                "demands": "d",
                "count": 16,
                "prefer_headroom": True,
            }
        }
    else:
        domain["forwarding"] = forwarding[preset]
    doc["questions"]["base"] = {"type": "placement", "demands": "d"}
    doc["questions"]["q"]["forwarding"] = {"from": "base"}
    model = build_model(doc)
    request = ask(model, "q")
    (study,) = attach(model, request, run(request)).studies
    assert study.value("delivered", 0) == [10]
    assert [study.value(name, 1) for name in AMOUNTS] == [
        [10],
        [0],
        [0],
        [10],
        [0],
    ]


def test_combined_flow_members_keep_network_index_order() -> None:
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"s": {"count": 10}, "t": {}},
                "links": {"st": {"ends": ["s", "t"], "capacity": 10}},
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {
                "d": {
                    "source": ["s[2]", "s[10]"],
                    "destination": "t",
                    "rate": 8,
                    "mode": "combine",
                }
            },
            "questions": {"q": {"type": "placement", "demands": "d"}},
        }
    )
    result = run(ask(model, "q"))
    (row,) = result.native.rows
    assert model.nodes.address(row.flow.sources) == ["s[2]", "s[10]"]
    assert result.native.delivered.tolist() == [[8]]


def test_pairwise_placement_delivers_both_source_shares() -> None:
    model = build_model(
        {
            "network": {
                "nodes": {"a": {}, "b": {}, "t": {}},
                "links": {
                    "at": {"ends": ["a", "t"], "capacity": 5},
                    "bt": {"ends": ["b", "t"], "capacity": 4},
                },
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {
                "d": {
                    "source": ["a", "b"],
                    "destination": "t",
                    "rate": 8,
                    "mode": "pairwise",
                }
            },
            "questions": {"q": {"type": "placement", "demands": "d"}},
        }
    )
    request = ask(model, "q")
    study = attach(model, request, run(request)).studies[0]
    assert study.value("delivered", 0) == [8]


def test_placement_asks_a_demand_at_its_groups_scale() -> None:
    model = build_model(
        {
            "network": {
                "nodes": {"a": {}, "b": {}},
                "links": {"ab": {"ends": ["a", "b"], "capacity": 10}},
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {
                "g": {
                    "scale": 2,
                    "demands": {"d": {"source": "a", "destination": "b", "rate": 4}},
                }
            },
            "questions": {"q": {"type": "placement", "demands": "g"}},
        }
    )
    request = ask(model, "q")
    study = attach(model, request, run(request)).studies[0]
    assert study.value("offered", 0) == [8]


def test_one_parallel_wire_fails_in_both_directions() -> None:
    model = build_model(
        {
            "network": {
                "nodes": {"a": {}, "b": {}},
                "links": {"wire": {"count": 2, "ends": ["a", "b"], "capacity": 3}},
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {
                "ab": {"source": "a", "destination": "b", "rate": 6},
                "ba": {"source": "b", "destination": "a", "rate": 6},
            },
            "failures": {"cut": {"links": "wire[1]"}},
            "questions": {
                "q": {
                    "type": "placement",
                    "demands": "**",
                    "failures": "cut",
                }
            },
        }
    )
    request = ask(model, "q")
    (study,) = attach(
        model, request, run(request, outputs=Outputs(edge_flows=True))
    ).studies
    assert study.failure(1) is None
    assert study.chances == (0, 1)
    assert study.value("delivered", 1) == [3, 3]
    assert loads_by_end(study, 1, (0, 1)) == ([0, 3], [0, 3])


@pytest.mark.parametrize("drawn", [False, True])
def test_max_flow_reads_each_converged_failure_case(drawn: bool) -> None:
    model = build_model(
        {
            "network": {
                "nodes": {"a": {}, "b": {}},
                "links": {"wire": {"count": 2, "ends": ["a", "b"], "capacity": 3}},
            },
            "failures": {"cut": {"links": "wire[2]"}},
            "questions": {
                "q": {
                    "type": "max_flow",
                    "source": ["a", "b"],
                    "destination": "b",
                    "mode": "pairwise",
                    "failures": "cut",
                    **({"iterations": 1, "seed": 0} if drawn else {}),
                },
            },
        }
    )
    request = ask(model, "q")
    (study,) = attach(
        model, request, run(request, outputs=Outputs(min_cut=True, residual=True))
    ).studies
    if drawn:
        assert study.occurrences == (0, 1)
        assert study.cases is not None
        first, (number, state, picks) = study.cases.traces
        assert (first, number, state) == (None, 0, 0)
        assert cause_labels(model, picks) == (("cut", "wire[2]"),)
    assert study.value("flow", 0) == [6, 0]
    assert study.value("flow", 1) == [3, 0]
    wire1, wire2 = map(int, model.links.rows(("wire[1]", "wire[2]")))
    assert study.output("min_cut", 0) == (
        OutputRow(0, 0, MinCut((from_a(model, wire1), from_a(model, wire2)))),
        OutputRow(1, 0, OutputUnavailable("inapplicable")),
    )
    assert study.output("min_cut", 1) == (
        OutputRow(0, 0, MinCut((from_a(model, wire1),))),
        OutputRow(1, 0, OutputUnavailable("inapplicable")),
    )
    residual, self_pair = study.output("residual", 1)
    assert (residual.position, residual.expansion) == (0, 0)
    assert residual.value.link_rows == (wire1, wire2)
    # Saturating wire 1 spends its forward capacity. Wire 2 carries no flow.
    assert residual.value.values.tolist() == [[0, 0], [6144, 0]]
    assert self_pair == OutputRow(1, 0, OutputUnavailable("inapplicable"))


def test_min_cut_positions_keep_both_placement_expansions() -> None:
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"A": {}, "B": {}, "T": {}},
                "links": {
                    "at": {"ends": ["A", "T"], "capacity": 2},
                    "bt": {"ends": ["B", "T"], "capacity": 3},
                },
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "centralized_te"}}
            },
            "demands": {
                "d": {
                    "source": ["A", "B"],
                    "destination": "T",
                    "mode": "pairwise",
                    "rate": 20,
                }
            },
            "questions": {"q": {"type": "placement", "demands": "d"}},
        }
    )
    request = ask(model, "q")
    (study,) = attach(
        model, request, run(request, outputs=Outputs(min_cut=True))
    ).studies
    at, bt = map(int, model.links.rows(("at", "bt")))
    assert study.output("min_cut", 0) == (
        OutputRow(0, 0, MinCut((from_a(model, at),))),
        OutputRow(0, 1, MinCut((from_a(model, bt),))),
    )


def test_healthy_residual_is_populated_in_each_state() -> None:
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {name: {"local_repair": False} for name in ("A", "B", "T")},
                "links": {
                    "ab": {"ends": ["A", "B"], "capacity": 10},
                    "at": {"ends": ["A", "T"], "capacity": 4, "metric": 3},
                    "bt": {"ends": ["B", "T"], "capacity": 3},
                },
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "A", "destination": "T", "rate": 3}},
            "failures": {"cut": {"links": "bt"}},
            "questions": {
                "base": {"type": "placement", "demands": "d"},
                "kept": {
                    "type": "placement",
                    "demands": "d",
                    "failures": "cut",
                    "forwarding": {"from": "base"},
                },
                "q": {
                    "type": "placement",
                    "demands": "d",
                    "failures": "cut",
                },
            },
        }
    )
    request = ask(model, "q")
    (study,) = attach(
        model, request, run(request, outputs=Outputs(residual=True))
    ).studies
    for case, expected in (
        (0, [[7, 4, 0], [10, 4, 3]]),
        (1, [[10, 1, 0], [10, 4, 0]]),
    ):
        (residual,) = study.output("residual", case)
        assert isinstance(residual.value, DenseReading)
        assert residual.value.values.tolist() == expected

    kept = ask(model, "kept")
    (installed,) = attach(
        model, kept, run(kept, outputs=Outputs(residual=True))
    ).studies
    for case, expected in ((0, [[7, 4, 0], [10, 4, 3]]), (1, [[7, 4, 0], [10, 4, 0]])):
        (row,) = installed.output("residual", case)
        assert row.value.values.tolist() == expected


def test_pooled_flow_reports_physical_directions_in_typed_boundary() -> None:
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"A": {}, "B": {}, "T": {}},
                "links": {
                    "at": {"ends": ["A", "T"], "capacity": 5},
                    "bt": {"ends": ["B", "T"], "capacity": 5},
                },
            },
            "domains": {
                "net": {
                    "nodes": "**",
                    "meshes": {
                        "te": {
                            "routing": "centralized_te",
                            "count": {"up_to": 256},
                            "demands": "d",
                            "prefer_headroom": True,
                        }
                    },
                }
            },
            "demands": {
                "d": {
                    "source": ["A", "B"],
                    "destination": "T",
                    "mode": "combine",
                    "rate": 10,
                }
            },
            "questions": {
                "q": {
                    "type": "placement",
                    "demands": "d",
                }
            },
        }
    )
    request = ask(model, "q")
    (study,) = attach(
        model,
        request,
        run(request, outputs=Outputs(saturated_boundary_edges=True, residual=True)),
    ).studies
    a, b = map(int, model.nodes.rows(("A", "B")))
    assert study.value("delivered", 0) == [10]
    at, bt = map(int, model.links.rows(("at", "bt")))
    assert study.output("saturated_boundary_edges", 0) == (
        OutputRow(0, 0, (DirectedEdge(at, a), DirectedEdge(bt, b))),
    )
    (residual,) = study.output("residual", 0)
    assert isinstance(residual.value, DenseReading)
    assert residual.value.ingress == ()
    assert residual.value.values.tolist() == [[0, 0], [5, 5]]


def test_dense_residual_reads_a_cut_link_by_model_row() -> None:
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"A": {}, "B": {}, "T": {}},
                "links": {
                    "bundle": {
                        "ends": ["A", "B"],
                        "links": {
                            "wire": {"ends": ["A", "B"], "count": 2, "capacity": 7}
                        },
                    },
                    "side": {"ends": ["A", "T"], "capacity": 100},
                },
            },
            "questions": {
                "q": {
                    "type": "max_flow",
                    "source": "A",
                    "destination": "B",
                }
            },
        }
    )
    request = ask(model, "q")
    (study,) = attach(
        model, request, run(request, outputs=Outputs(min_cut=True, residual=True))
    ).studies
    cuts = study.output("min_cut", 0)
    residual = study.output("residual", 0)
    assert isinstance(cuts, tuple) and isinstance(cuts[0].value, MinCut)
    assert isinstance(residual, tuple) and isinstance(residual[0].value, DenseReading)
    reading = residual[0].value
    first, second = map(int, model.links.rows(("bundle/wire[1]", "bundle/wire[2]")))
    (side,) = map(int, model.links.rows(("side",)))
    (holder,) = map(int, model.links.rows(("bundle",)))
    assert reading.link_rows == (first, second, side)
    assert cuts[0].value.edges == (
        from_a(model, first),
        from_a(model, second),
    )
    assert reading.link(second) == (0, 7)
    assert reading.link(side) == (100, 100)
    with pytest.raises(ValueError, match="does not name a forwarding link"):
        reading.link(holder)


def test_routing_domains_require_forwarding_for_every_demand():
    doc = {
        "units": {"resolution": 1},
        "network": {
            "nodes": {"w": {}, "e": {}},
            "links": {"span": {"ends": ["w", "e"], "capacity": 10}},
        },
        "domains": {"access": {"nodes": "w"}, "core": {"nodes": "e"}},
        "demands": {
            "bulk": {"source": "w", "destination": "e", "rate": 9},
            "named": {"source": "w", "destination": "e", "rate": 1},
        },
        "questions": {"q": {"type": "placement", "demands": ["bulk", "named"]}},
    }
    with pytest.raises(Refused) as err:
        ask(build_model(doc), "q")
    issues = err.value.refusals
    (issue,) = issues
    assert (issue.rule, issue.elements) == ("no-forwarding", ("bulk",))
    assert issue.places[0].key_path == ("demands", "bulk", "source")
    doc["domains"]["access"]["forwarding"] = {"routing": "shortest_paths"}
    model = build_model(doc)
    request = ask(model, "q")
    assert attach(model, request, run(request)).studies[0].value("delivered", 0) == [
        9,
        1,
    ]


def _write(tmp_path: Path, text: str, filename: str = "question.yaml") -> Path:
    path = tmp_path / filename
    path.write_text(text, encoding="utf-8")
    return path


def _amounts(result: Result) -> list[tuple[int, int, int, int, int]]:
    study = result.studies[0]
    assert study.status == ("ok",)
    arrays = (
        study.offered,
        study.delivered,
        study.lost_capacity,
        study.lost_path,
        study.excused,
    )
    return list(zip(*(array[0].tolist() for array in arrays), strict=True))


def _loads(result: Result) -> tuple[list[int], list[int]]:
    study = result.studies[0]
    assert study.from_a is not None and study.from_b is not None
    return study.from_a[0].tolist(), study.from_b[0].tolist()


def _wire_keys(request: Request) -> list[tuple[str, str, str]]:
    cols = request.network
    return list(
        zip(
            request.model.links.address(cols.link_rows),
            request.model.nodes.address(cols.a),
            request.model.nodes.address(cols.b),
            strict=True,
        )
    )


def _ask_with_loads(model: Model) -> Request:
    return ask(model, "fit-loads")


def test_three_node_placement(tmp_path: Path) -> None:
    a = _write(
        tmp_path,
        "network: {nodes: {A: {}, B: {}}, links: {ab-small: {ends: [A, B], capacity: 4}}}",
        "left.yaml",
    )
    b = _write(
        tmp_path,
        """network:
  nodes: {C: {}}
  links:
    ab-large: {ends: [B, A], capacity: 6}
    bc: {ends: [B, C], capacity: 8}
domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}
demands: {ac: {source: A, destination: C, rate: 9}}
questions: {fit: {type: placement, demands: ac}}
""",
        "right.yaml",
    )
    load_file = _write(
        tmp_path,
        "questions: {fit-loads: {type: placement, demands: ac}}",
        "loads.yaml",
    )
    original = ask(read_model(EXAMPLE), "fit")
    # Parallel ECMP carries 4 on each A~B link. The two A~B paths
    # share B~C, whose capacity of 8 limits total delivery to 8.
    for paths in ([EXAMPLE], [a, b], [b, a]):
        model = compose_files(paths)
        request = ask(model, "fit")
        assert request == original and request.token is not original.token
        assert request.model is model
        assert (
            request.question,
            request.type,
            request.solver,
        ) == (
            "fit",
            "placement",
            "netgraph",
        )
        network = request.network
        assert network.link_rows.tolist() == [0, 1, 2]
        assert network.leaves.tolist() == [0, 1, 2]
        assert network.a.tolist() == [0, 0, 1]
        assert network.b.tolist() == [1, 1, 2]
        assert network.capacity.from_a.decode([0, 1, 2]) == [6, 4, 8]
        assert network.metric.from_a.decode([0, 1, 2]) == [1, 1, 1]
        assert (
            network.units.rate,
            network.units.resolution,
            network.units.precision,
        ) == (
            "Gb/s",
            "auto",
            Fraction(1, 1000),
        )
        assert request.demands.rows.tolist() == [0]
        assert request.demands.source.targets.tolist() == [0]
        assert request.demands.destination.targets.tolist() == [2]
        assert request.demands.rate.decode([0]) == [9]
        assert request.demands.priority.decode([0]) == [0]
        assert request.demands.mode == request.demands.group_mode == (Absent(),)
        assert request.demands.forwarding == (0,)
        assert request.forwarding_models[0].routing == "shortest_paths"
        assert request.forwarding_models[0].admission == "controlled"
        assert request.forwarding is None and len(request.states) == 1
        study = request.studies[0]
        assert (study.name, study.kind, study.iterations, study.seed) == (
            None,
            "exact",
            None,
            None,
        )
        assert study.cases is not None
        assert (
            study.cases.nodes.offsets.tolist()
            == study.cases.links.offsets.tolist()
            == [0, 0]
        )
        # The bound is .004 / 4.25, so q is 2^-11.
        assert prepare(request)._topology.q == Fraction(1, 2048)
        result = run(request)
        assert result.token is request.token and result.q == Fraction(1, 2048)
        assert _amounts(result) == [(18432, 16384, 2048, 0, 0)]
        assert result.studies[0].from_a is None and result.studies[0].from_b is None
        assert result.studies[0].declared == result.studies[0].resolved == (9,)
        assert result.studies[0].discarded == (0,)
        assert result.studies[0].discard_reason == (None,)
        answer = attach(model, request, result)
        assert (answer.question, answer.rate_unit) == (
            "fit",
            "Gb/s",
        )
        assert (answer.verdict, answer.violating) == (None, ())
        study = answer.studies[0]
        assert all(not hasattr(study, name) for name in AMOUNTS)
        actual = [study.value(field, 0) for field in AMOUNTS]
        assert actual == [[9], [8], [1], [0], [0]]
        with pytest.raises(ValueError, match="kept no public loads"):
            loads_by_end(answer.studies[0], 0, [0])

        loaded = compose_files([*paths, load_file])
        loaded_request = _ask_with_loads(loaded)
        loaded_result = run(loaded_request, outputs=Outputs(edge_flows=True))
        assert _loads(loaded_result) == ([8192, 8192, 16384], [0, 0, 0])
        loaded_study = attach(loaded, loaded_request, loaded_result).studies[0]
        rows = select(loaded, {"links": ["ab-small", "bc"]}).rows
        assert loads_by_end(loaded_study, 0, rows) == ([4, 8], [0, 0])


@pytest.mark.parametrize(
    ("line", "replacement", "scope", "key", "value"),
    [
        ("questions:", "units: {rate: Mb/s}\nquestions:", "units", "rate", "Mb/s"),
        ("questions:", "units: {resolution: 1}\nquestions:", "units", "resolution", 1),
        (
            "routing: shortest_paths",
            "routing: shortest_paths, allocation: optimized",
            "domain",
            "allocation",
            "optimized",
        ),
    ],
)
def test_written_engine_options(
    tmp_path: Path, line: str, replacement: str, scope: str, key: str, value: str | int
) -> None:
    text = EXAMPLE.read_text(encoding="utf-8")
    model = read_model(_write(tmp_path, text.replace(line, replacement)))
    assert read_model(_write(tmp_path, write_model(model), "written.yaml")) == model
    request = ask(model, "fit")
    if scope == "units":
        assert getattr(request.network.units, key) == value
    else:
        assert (
            request.forwarding_models[request.demands.forwarding[0]].options[key]
            == value
        )
    result = run(request)
    assert attach(model, request, result).studies[0].value("delivered", 0) == [8]


def test_missing_question_and_self_demand(tmp_path: Path) -> None:
    text = EXAMPLE.read_text(encoding="utf-8")
    model = read_model(EXAMPLE)
    with pytest.raises(Refused) as error:
        ask(model, "none")
    assert (error.value.refusals[0].rule, error.value.refusals[0].elements) == (
        "name-does-not-resolve",
        ("none",),
    )
    model = read_model(
        _write(tmp_path, text.replace("destination: C", "destination: A"))
    )
    assert model.demands.relation("destination").targets.tolist() == [0]
    request = ask(model, "fit")
    study = attach(model, request, run(request)).studies[0]
    assert study.value("offered", 0) == [0]
    assert study.account("discarded") == [9]
    assert study.discard_reasons == ("self_pair",)


def test_metric_affects_placement(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        """network:
  nodes: {A: {}, B: {}, C: {}}
  links:
    ab: {ends: [A, B], capacity: 10}
    bc: {ends: [B, C], capacity: 10}
    direct: {ends: [A, C], capacity: 10, metric: 5}
domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}
demands: {d: {source: A, destination: C, rate: 4}}
questions: {fit: {type: placement, demands: d}}
""",
    )
    result = run(ask(read_model(path), "fit"), outputs=Outputs(edge_flows=True))
    assert result.q == Fraction(1, 512)
    assert _amounts(result) == [(2048, 2048, 0, 0, 0)]
    assert _loads(result) == ([2048, 2048, 0], [0, 0, 0])


def test_placement_no_path(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        """network: {nodes: {A: {}, B: {}}}
domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}
demands: {d: {source: A, destination: B, rate: 3}}
questions: {fit: {type: placement, demands: d}}
""",
    )
    # There are no capacity bounds. The offer bound is .001 * 3.
    result = run(ask(read_model(path), "fit"), outputs=Outputs(edge_flows=True))
    assert result.q == Fraction(1, 512)
    assert _amounts(result) == [(1536, 0, 0, 1536, 0)]
    assert _loads(result) == ([], [])


@pytest.mark.parametrize(
    ("rate", "asked", "loss"), [(8, 16384, 0), (8.0001220703125, 16385, 1)]
)
def test_fit_at_automatic_resolution(
    tmp_path: Path, rate: float, asked: int, loss: int
) -> None:
    # Exactly 8 fits. Even a quarter of a quantum extra asks for another unit.
    text = EXAMPLE.read_text(encoding="utf-8").replace("rate: 9", f"rate: {rate}")
    request = ask(read_model(_write(tmp_path, text)), "fit")
    assert request.demands.rate.decode([0]) == [rate]
    result = run(request)
    assert result.q == Fraction(1, 2048)
    assert _amounts(result) == [(asked, 16384, loss, 0, 0)]


def test_parallel_wires_keep_native_order(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        """network:
  nodes: {A: {}, B: {}}
  links:
    z-first: {ends: [A, B], capacity: 4}
    a-second: {ends: [A, B], capacity: 6}
domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}
demands: {d: {source: B, destination: A, rate: 1.0009765625}}
questions: {fit: {type: placement, demands: d}}
""",
    )
    # q = 2^-10: .004 / 3.5 is the binding upper bound.
    # The 1025 reverse units split 513 to native link A|B|0 and 512 to A|B|1.
    request = ask(read_model(path), "fit")
    assert _wire_keys(request) == [("a-second", "A", "B"), ("z-first", "A", "B")]
    result = run(request, outputs=Outputs(edge_flows=True))
    assert result.q == Fraction(1, 1024)
    assert _amounts(result) == [(1025, 1025, 0, 0, 0)]
    assert _loads(result) == ([0, 0], [513, 512])


def test_engine_priorities_keep_native_order(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        """network:
  nodes: {A: {}, B: {}}
  links: {wire: {ends: [A, B], capacity: 1}}
domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}
demands:
  gold:
    priority: 2
    demands:
      z-first: {source: A, destination: B, rate: 1}
      a-second: {source: A, destination: B, rate: 1}
questions: {fit: {type: placement, demands: gold}}
""",
    )
    request = ask(read_model(path), "fit")
    assert request.model.demands.address(request.demands.rows) == [
        "gold/a-second",
        "gold/z-first",
    ]
    assert request.demands.priority.decode([0, 1]) == [2, 2]
    result = run(request, outputs=Outputs(edge_flows=True))
    assert result.q == Fraction(1, 8192)
    assert _amounts(result) == [(8192, 4096, 4096, 0, 0)] * 2
    assert _loads(result) == ([8192], [0])
    text = path.read_text(encoding="utf-8").replace(
        "rate: 1}", "rate: 1, priority: 0}", 1
    )
    request = ask(read_model(_write(tmp_path, text)), "fit")
    assert request.model.demands.address(request.demands.rows) == [
        "gold/z-first",
        "gold/a-second",
    ]
    assert request.demands.priority.decode([0, 1]) == [0, 2]
    assert _amounts(run(request, outputs=Outputs(edge_flows=True))) == [
        (8192, 8192, 0, 0, 0),
        (8192, 0, 8192, 0, 0),
    ]


def test_legal_names_with_native_delimiter(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        """network:
  nodes: {a: {}, 'a|b': {}, 'b|c': {}, c: {}}
  links:
    first: {ends: [a, 'b|c'], capacity: 4}
    second: {ends: ['a|b', c], capacity: 4}
domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}
demands: {d: {source: 'a|b', destination: c, rate: 3}}
questions: {fit: {type: placement, demands: d}}
""",
    )
    request = ask(read_model(path), "fit")
    assert _wire_keys(request) == [("first", "a", "b|c"), ("second", "a|b", "c")]
    result = run(request, outputs=Outputs(edge_flows=True))
    assert result.q == Fraction(1, 1024)
    assert _amounts(result) == [(3072, 3072, 0, 0, 0)]
    assert _loads(result) == ([0, 3072], [0, 0])


def test_wide_wire_capacity_keeps_its_last_bit() -> None:
    amount = 2**53 + 1
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"a": {}, "b": {}},
                "links": {"ab": {"ends": ["a", "b"], "capacity": amount}},
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "a", "destination": "b", "rate": amount}},
            "questions": {"fit": {"type": "placement", "demands": "d"}},
        }
    )
    request = ask(model, "fit")
    assert (
        _amounts(run(request)) == _amounts(run(request)) == [(amount, amount, 0, 0, 0)]
    )


@pytest.mark.parametrize(
    "capacity,resolution,up,healthy,reduced",
    [
        ("2.48832", "0.0009765625", 3, 10192, 7644),
        # Two circuits total 5. After a cut, 2.5 carries only two units.
        ("2.5", "1", 1, 5, 2),
        ("0.21428571428571427", "1", 7, 1, 1),
        # Seven of eight circuits retain exactly 0.99999999999999995.
        # Converting the reduction to binary64 first gives 1.0 instead.
        ("0.14285714285714285", "1", 7, 1, 0),
    ],
)
def test_exact_circuit_capacities_in_healthy_and_reduced_cases(
    tmp_path: Path, capacity: str, resolution: str, up: int, healthy: int, reduced: int
) -> None:
    path = _write(
        tmp_path,
        f"""
units: {{resolution: {resolution}}}
physical: {{P1: {{}}, P2: {{}}, pa: {{ends: [P1, P2]}}, pb: {{ends: [P1, P2]}}}}
network:
  nodes: {{x: {{location: P1}}, y: {{location: P2}}}}
  links: {{wire: {{ends: [x, y], capacity: {str(Decimal(str(capacity)) * (up + 1))}, via: {{pa: 1, pb: {up}}}}}}}
domains: {{net: {{nodes: "**", forwarding: {{routing: shortest_paths}}}}}}
demands: {{d: {{source: x, destination: y, rate: 100}}}}
failures: {{cut-a: {{physical: pa}}}}
questions: {{fit: {{type: placement, demands: d, failures: cut-a}}}}
""",
    )
    request = ask(read_model(path), "fit")
    if reduced == 0:
        with pytest.raises(Refused, match="below one unit") as refused:
            run(request)
        assert refused.value.refusals[0].places[0].key_path == ("failures", "cut-a")
        return
    result = run(request)
    assert result.q == Fraction(resolution)
    (study,) = result.studies
    assert study.offered[:, 0].tolist() == [100 / result.q] * 2
    assert study.delivered[:, 0].tolist() == [healthy, reduced]
    assert study.lost_capacity[:, 0].tolist() == [
        100 / result.q - healthy,
        100 / result.q - reduced,
    ]


def test_native_capacity_sum_refusal(tmp_path: Path) -> None:
    source = EXAMPLE.read_text(encoding="utf-8")
    # At the coarsest q=2**32, the sum of four directions reaches 2**62.
    text = (
        source.replace("capacity: 4", f"capacity: {2**92}")
        .replace("capacity: 6", f"capacity: {2**92}")
        .replace("capacity: 8", f"capacity: {2**32}")
    )
    request = ask(read_model(_write(tmp_path, text)), "fit")
    with pytest.raises(Refused, match="augmented capacity sum reaches the units bound"):
        prepare(request)
    assert _amounts(run(ask(read_model(EXAMPLE), "fit")))[0][1] == 16384


@pytest.mark.parametrize(
    ("original", "changed", "field", "place"),
    [
        (
            "capacity: 4",
            "capacity: -4",
            "capacity",
            (4, 40, ("network", "links", "ab-small", "capacity")),
        ),
        ("rate: 9", "rate: -5", "rate", (9, 41, ("demands", "ac", "rate"))),
    ],
)
def test_negative_amounts_refused_at_read(
    tmp_path: Path,
    original: str,
    changed: str,
    field: str,
    place: tuple[int, int, tuple[str, ...]],
) -> None:
    text = EXAMPLE.read_text(encoding="utf-8").replace(original, changed)
    path = _write(tmp_path, text)
    with pytest.raises(Refused, match=f"{field} must be a nonnegative number") as error:
        read_model(path)
    assert len(error.value.refusals) == 1
    refusal = error.value.refusals[0]
    assert refusal.rule == "range" and refusal.places == (Place(str(path), *place),)
    assert _amounts(run(ask(read_model(EXAMPLE), "fit"))) == [
        (18432, 16384, 2048, 0, 0)
    ]


def test_request_and_placement_independent_of_file_order(tmp_path: Path) -> None:
    main = """network:
  nodes: {B: {}, X: {count: 10}, A: {}}
  links: {w: {ends: [A, B], capacity: 1}}
domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}
questions: {fit: {type: placement, demands: gold}}
"""
    b = "demands: {gold: {priority: 0, demands: {b: {source: A, destination: B, rate: 1}}}}"
    a = "demands: {gold: {priority: 0, demands: {a: {source: A, destination: B, rate: 1}}}}"
    pa, pb = _write(tmp_path, a, "a.yaml"), _write(tmp_path, main + b, "b.yaml")
    one = _write(
        tmp_path,
        main
        + """demands:
  gold:
    priority: 0
    demands:
      b: {source: A, destination: B, rate: 1}
      a: {source: A, destination: B, rate: 1}
""",
        "one.yaml",
    )
    requests = [
        ask(compose_files(paths), "fit") for paths in ([pa, pb], [pb, pa], [one])
    ]
    assert requests[0] == requests[1] == requests[2]
    for request in requests:
        assert request.model.nodes.address(request.network.leaves) == [
            "A",
            "B",
            *[f"X[{i}]" for i in range(1, 11)],
        ]
        assert request.model.demands.address(request.demands.rows) == [
            "gold/a",
            "gold/b",
        ]
        answer = attach(request.model, request, run(request))
        assert answer.studies[0].value("delivered", 0) == [Fraction(1, 2)] * 2


def test_parallel_placement_independent_of_file_order(tmp_path: Path) -> None:
    a = _write(
        tmp_path,
        "network: {nodes: {A: {}, B: {}}, links: {low: {ends: [A, B], capacity: 2}}}",
        "a.yaml",
    )
    b = _write(
        tmp_path,
        "network: {links: {high: {ends: [A, B], capacity: 8}}}\n"
        'domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}\n'
        "demands: {d: {source: A, destination: B, rate: 6}}\n"
        "questions: {fit: {type: placement, demands: d}}",
        "b.yaml",
    )
    left = ask(compose_files([a, b]), "fit")
    right = ask(compose_files([b, a]), "fit")
    assert left == right
    for request in (left, right):
        answer = attach(
            request.model, request, run(request, outputs=Outputs(edge_flows=True))
        )
        # At q=1/2048, 8193 units split with the extra unit on high.
        # The next unit would put 4097 on low, exceeding its 4096.
        assert answer.q == Fraction(1, 2048)
        assert answer.studies[0].value("delivered", 0) == [Fraction(8193, 2048)]
        assert loads_by_end(answer.studies[0], 0, [0, 1]) == (
            [Fraction(4097, 2048), 2],
            [0, 0],
        )


@pytest.mark.parametrize("metric", [0, 1.5])
def test_metric_range_at_read_and_engine(tmp_path: Path, metric: float) -> None:
    text = EXAMPLE.read_text(encoding="utf-8").replace(
        "capacity: 4}", f"capacity: 4, metric: {metric}}}"
    )
    path = _write(tmp_path, text)
    if metric == 0:
        request = ask(read_model(path), "fit")
        assert request.network.metric.from_a.decode([1]) == [0]
        with pytest.raises(Refused, match="integer outside") as refusal:
            run(request)
        assert refusal.value.refusals[0].places[0].key_path == (
            "network",
            "links",
            "ab-small",
            "metric",
        )
        assert refusal.value.__cause__.path[0] == "link_metric"
    else:
        with pytest.raises(Refused) as error:
            read_model(path)
        assert error.value.refusals[0].rule == "range"
        assert error.value.refusals[0].places == (
            Place(str(path), 4, 51, ("network", "links", "ab-small", "metric")),
        )
    assert ask(read_model(EXAMPLE), "fit").network.metric.from_a.decode([0, 1, 2]) == [
        1,
        1,
        1,
    ]


def test_attach_checks_identity_and_keeps_wide_units() -> None:
    model = read_model(EXAMPLE)
    other = read_model(EXAMPLE)
    request, again = ask(model, "fit"), ask(model, "fit")
    result = run(request)
    assert model == other and request == again
    with pytest.raises(ValueError, match="another request"):
        attach(model, again, result)
    with pytest.raises(ValueError, match="another model"):
        attach(other, request, result)
    assert attach(model, request, result).studies[0].value("delivered", 0) == [8]
    amount = 18014398509481983
    wide = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"A": {}, "B": {}},
                "links": {"ab": {"ends": ["A", "B"], "capacity": amount}},
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "A", "destination": "B", "rate": amount}},
            "questions": {"fit": {"type": "placement", "demands": "d"}},
        }
    )
    request = ask(wide, "fit")
    answer = attach(wide, request, run(request))
    assert answer.studies[0].value("delivered", 0) == [amount]


def test_zero_offer_keeps_its_physical_end(tmp_path):
    model = read_model(
        _write(
            tmp_path,
            """network:
  nodes: {A: {}, B: {}}
  links: {l: {ends: [A, B], capacity: 1}}
domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}
demands: {d: {source: A, destination: B, rate: 0}}
questions: {fit: {type: placement, demands: d}}
""",
        )
    )
    request = ask(model, "fit")
    assert request.demands.source.targets.tolist() == [0]
    result = run(request, outputs=Outputs(edge_flows=True))
    assert _amounts(result) == [(0, 0, 0, 0, 0)]
    assert _loads(result) == ([0], [0])
    assert result.studies[0].declared == (0,)
    assert result.studies[0].resolved == (0,)
    assert result.studies[0].discarded == (0,)
    assert result.studies[0].discard_reason == (None,)


@pytest.mark.parametrize(
    ("target", "label", "group_mode", "reason"),
    [
        ("b", "m", "group_pairwise", "filtered"),
        ("a", "m", "group_pairwise", "filtered"),
        ("b", "n", "group_pairwise", None),
    ],
)
def test_group_pairwise_filters_equal_labels_before_pairing_leaves(
    tmp_path: Path, target: str, label: str, group_mode: str, reason: str | None
) -> None:
    path = _write(
        tmp_path,
        f"""network:
  nodes: {{a: {{attrs: {{metro: m}}}}, b: {{attrs: {{metro: {label}}}}}}}
  links: {{ab: {{ends: [a, b], capacity: 100}}}}
domains: {{net: {{nodes: "**", forwarding: {{routing: shortest_paths}}}}}}
demands:
  d:
    source: {{nodes: a, group_by: attrs.metro}}
    destination: {{nodes: {target}, group_by: attrs.metro}}
    mode: pairwise
    group_mode: {group_mode}
    rate: 10
questions: {{fit: {{type: placement, demands: d}}}}
""",
    )
    if reason == "filtered":
        with pytest.raises(Refused, match="finds no pair of different labels"):
            ask(read_model(path), "fit")
        return
    model = read_model(path)
    request = ask(model, "fit")
    study = attach(model, request, run(request)).studies[0]
    placed = 10 if reason is None else 0
    assert study.value("offered", 0) == [placed]
    assert study.value("delivered", 0) == [placed]
    assert study.value("lost_path", 0) == [0]
    assert study.account("declared") == [10]
    assert study.account("resolved") == [placed]
    assert study.account("discarded") == [10 - placed]
    assert study.discard_reasons == (reason,)


def test_group_labels_compare_map_contents(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        """network:
  nodes:
    a: {attrs: {metro: {x: 1, y: 2}, role: source}}
    b: {attrs: {metro: {y: 2, x: 1}, role: target}}
  links: {ab: {ends: [a, b], capacity: 100}}
domains: {net: {nodes: "**", forwarding: {routing: shortest_paths}}}
demands:
  d:
    source: {nodes: a, group_by: attrs.metro}
    destination: {nodes: b, group_by: attrs.metro}
    mode: pairwise
    group_mode: group_pairwise
    rate: 10
questions: {fit: {type: placement, demands: d}}
""",
    )
    with pytest.raises(Refused, match="finds no pair of different labels"):
        ask(read_model(path), "fit")


@pytest.mark.parametrize(
    ("mode", "group", "target_label", "delivered"),
    [
        ("pairwise", "per_group", "2", None),
        ("pairwise", "group_pairwise", "2", None),
        ("combine", "group_pairwise", "2", None),
        ("pairwise", "per_group", 2, 9),
        ("pairwise", "group_pairwise", 3, 9),
        ("combine", "per_group", "2", None),
    ],
)
def test_label_spelling_across_both_ends(
    mode: str, group: str, target_label: int | str, delivered: int | None
) -> None:
    doc = {
        "units": {"resolution": 1},
        "network": {
            "nodes": {
                "w": {"attrs": {"metro": 2}},
                "e": {"attrs": {"metro": target_label}},
            },
            "links": {"l": {"ends": ["w", "e"], "capacity": 10}},
        },
        "domains": {
            "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
        },
        "demands": {
            "d": {
                "source": {"nodes": "w", "group_by": "attrs.metro"},
                "destination": {"nodes": "e", "group_by": "attrs.metro"},
                "rate": 9,
                "mode": mode,
                "group_mode": group,
            }
        },
        "questions": {"q": {"type": "placement", "demands": "d"}},
    }
    if delivered is None:
        with pytest.raises(Refused) as error:
            build_model(doc)
        (issue,) = error.value.refusals
        assert issue.rule == "type"
        assert issue.elements == ("w", "e")
        assert set(place.key_path for place in issue.places) == {
            ("demands", "d", "source", "group_by"),
            ("demands", "d", "destination", "group_by"),
        }
        assert (
            issue.message
            == "write group labels of one type for 'w' and 'e'. Both spell '2'"
        )
    else:
        model = build_model(doc)
        request = ask(model, "q")
        (study,) = attach(model, request, run(request)).studies
        assert study.value("delivered", 0) == [delivered]


def test_pairwise_max_flow_keeps_each_pairs_loads() -> None:
    model = build_model(
        {
            "network": {
                "nodes": {name: dict[str, object]() for name in ("A", "B", "J", "T")},
                "links": {
                    "aj": {"ends": ["A", "J"], "capacity": 5},
                    "bj": {"ends": ["B", "J"], "capacity": 5},
                    "jt": {"ends": ["J", "T"], "capacity": 5},
                },
            },
            "questions": {
                "q": {
                    "type": "max_flow",
                    "source": ["A", "B"],
                    "destination": "T",
                    "mode": "pairwise",
                }
            },
        }
    )
    request = ask(model, "q")
    study = attach(
        model, request, run(request, outputs=Outputs(edge_flows=True))
    ).studies[0]
    rows = model.links.rows(["aj", "bj", "jt"])
    assert study.pairs == ((("A",), ("T",)), (("B",), ("T",)))
    assert study.value("flow", 0) == [5, 5]
    assert loads_by_end(study, 0, rows, pair=0) == ([5, 0, 5], [0, 0, 0])
    assert loads_by_end(study, 0, rows, pair=1) == ([0, 5, 5], [0, 0, 0])
    with pytest.raises(ValueError, match="study.pairs"):
        loads_by_end(study, 0, rows)


def test_placement_needs_one_controller_configuration():
    def config(scope):
        return {
            "routing": "wcmp_controller",
            "scope": scope,
            "igp_domain": {"nodes": "I"},
            "bgp_edge": {"nodes": ["S1", "S2", "T"]},
        }

    doc = {
        "units": {"resolution": 1},
        "network": {
            "nodes": dict.fromkeys(("S1", "S2", "I", "T"), {}),
            "links": {
                n: {"ends": [a, b], "capacity": 10}
                for n, a, b in (("l1", "S1", "I"), ("l2", "S2", "I"), ("out", "I", "T"))
            },
        },
        "domains": {
            "one": {"nodes": "S1", "forwarding": config("next_hop")},
            "two": {"nodes": "S2", "forwarding": config("all_routers")},
        },
        "demands": {
            "first": {"source": "S1", "destination": "T", "rate": 1},
            "second": {"source": "S2", "destination": "T", "rate": 1},
        },
        "questions": {"fit": {"type": "placement", "demands": "**"}},
    }
    with pytest.raises(Refused, match="same controller") as err:
        run(ask(build_model(doc), "fit"))
    assert err.value.refusals[0].places[0].key_path == (
        "domains",
        "two",
        "forwarding",
        "routing",
    )
    doc["domains"]["two"]["forwarding"] = config("next_hop")
    model = build_model(doc)
    request = ask(model, "fit")
    assert attach(model, request, run(request)).studies[0].value("delivered", 0) == [
        1,
        1,
    ]


def _group_placement(link, *, ends=("X1", "T"), failure=False):
    question = {"type": "placement", "demands": "d"}
    if failure:
        question["failures"] = "cut"
    return build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"X1": {}, "T": {}},
                "links": {"xt": {"ends": ends, "capacity": 10}},
            },
            "domains": {
                "inside": {
                    "nodes": "X1",
                    "forwarding": {
                        "routing": "wcmp_controller",
                        "scope": "group",
                        "igp_domain": {"nodes": "X1"},
                        "bgp_edge": {"nodes": "T"},
                        "forwarding_groups": {
                            "hop": {"router": "X1", "groups": [{"link": link}]}
                        },
                    },
                },
                "border": {"nodes": "T"},
            },
            "demands": {"d": {"source": "X1", "destination": "T", "rate": 1}},
            "failures": {"cut": {"links": "xt"}},
            "questions": {"fit": question},
        }
    )


@pytest.mark.parametrize("link", ["xt", {"link": "xt", "from": "X1", "to": "T"}])
def test_forwarding_groups_bind_model_links_and_both_wire_spellings(link):
    for ends in (("X1", "T"), ("T", "X1")):
        model = _group_placement(link, ends=ends)
        request = ask(model, "fit")
        (study,) = attach(model, request, run(request)).studies
        assert study.value("delivered", 0) == [1]


def test_failure_policy_refuses_igp_programming_at_the_authored_group() -> None:
    model = _group_placement("xt", failure=True)
    with pytest.raises(Refused) as error:
        run(ask(model, "fit"))
    (issue,) = error.value.refusals
    assert issue.rule == "engine-refused"
    assert issue.places[0].key_path == (
        "domains",
        "inside",
        "forwarding",
        "forwarding_groups",
        "hop",
    )
    assert (
        "forwarding_groups.hop: router X1 is inside routing.igp_domain" in issue.message
    )


@pytest.mark.parametrize("definition", ["routes", "supports", "weights"])
def test_directed_link_definitions_use_address_order_for_both_end_spellings(definition):
    edge = {"link": "chosen", "from": "X1"}
    if definition == "routes":
        policy = {
            "routing": "pinned",
            "routes": {"path": {"head": "X1", "links": ["chosen"]}},
        }
    elif definition == "supports":
        policy = {
            "routing": "pinned",
            "routes": {"path": {"head": "X1", "support": "dag"}},
            "supports": {"dag": {"edges": [edge]}},
        }
    else:
        policy = {
            "routing": "shortest_paths",
            "allocation": "weighted",
            "edge_weights": "w",
            "weights": {
                "w": {
                    "entries": [
                        {"router": "X1", "link": "chosen", "value": 1},
                        {"router": "X1", "link": "other", "value": 0},
                    ]
                }
            },
        }
    for ends in (("X1", "T"), ("T", "X1")):
        model = build_model(
            {
                "network": {
                    "nodes": {"X1": {}, "T": {}},
                    "links": {
                        "chosen": {"ends": ends, "capacity": 10},
                        "other": {"ends": ["T", "X1"], "capacity": 10},
                    },
                },
                "domains": {"net": {"nodes": "**", "forwarding": policy}},
                "demands": {"d": {"source": "X1", "destination": "T", "rate": 3}},
                "questions": {
                    "q": {
                        "type": "placement",
                        "demands": "d",
                    }
                },
            }
        )
        request = ask(model, "q")
        (study,) = attach(
            model, request, run(request, outputs=Outputs(edge_flows=True))
        ).studies
        assert study.value("delivered", 0) == [3]
        rows = model.links.rows(("chosen", "other"))
        src, dst = map(int, model.nodes.rows(("X1", "T")))
        assert study.loads(0, rows) == [{src: 3, dst: 0}, {src: 0, dst: 0}]


def test_forward_direction_uses_numeric_address_order():
    model = build_model(
        {
            "network": {
                "nodes": {"r": {"count": 10}},
                "links": {
                    "large": {"ends": ["r[10]", "r[2]"], "capacity": 30},
                    "small": {"ends": ["r[2]", "r[10]"], "capacity": 10},
                },
            },
            "domains": {
                "net": {
                    "nodes": "**",
                    "forwarding": {
                        "routing": "shortest_paths",
                        "allocation": "weighted",
                        "edge_weights": "split",
                        "weights": {
                            "split": {
                                "entries": [
                                    {"router": "r[2]", "link": "large", "value": 3},
                                    {"router": "r[2]", "link": "small", "value": 1},
                                ]
                            }
                        },
                    },
                }
            },
            "demands": {"d": {"source": "r[2]", "destination": "r[10]", "rate": 40}},
            "questions": {
                "q": {
                    "type": "placement",
                    "demands": "d",
                }
            },
        }
    )
    request = ask(model, "q")
    (study,) = attach(
        model, request, run(request, outputs=Outputs(edge_flows=True))
    ).studies
    assert study.value("delivered", 0) == [40]
    src, dst = map(int, model.nodes.rows(("r[2]", "r[10]")))
    assert study.loads(0, model.links.rows(("large", "small"))) == [
        {src: 30, dst: 0},
        {src: 10, dst: 0},
    ]


def test_route_address_refusal_names_the_scope_and_the_bad_node():
    model = build_model(
        {
            "network": {
                "nodes": {"a": {}, "t": {}},
                "links": {"at": {"ends": ["a", "t"], "capacity": 10}},
            },
            "domains": {
                "net": {
                    "nodes": "**",
                    "forwarding": {
                        "routing": "pinned",
                        "routes": {"r": {"nodes": ["a", "absent", "t"]}},
                    },
                }
            },
            "demands": {"d": {"source": "a", "destination": "t", "rate": 1}},
            "questions": {"fit": {"type": "placement", "demands": "d"}},
        }
    )
    with pytest.raises(Refused) as err:
        ask(model, "fit")
    (issue,) = err.value.refusals
    assert issue.rule == "name-does-not-resolve"
    assert issue.places[0].key_path == (
        "domains",
        "net",
        "forwarding",
        "routes",
        "r",
        "nodes",
        Index(1),
    )
    assert "one leaf node, got 'absent'" in issue.message


def test_optional_engine_module_public_names() -> None:
    assert {name for name in vars(frontend) if not name.startswith("_")} == {
        "LoadSelection",
        "RefusedRoute",
        "SelectedResult",
        "place_tunnels",
        "refused_routes",
        "run",
    }


def test_ladder_bare_places_every_demand_in_full() -> None:
    statement = EXAMPLE.parent / "statement"
    # By hand, shortest paths by metric with an even split over equal next hops (the metrics: a site link's
    # held links take its metric, dc1-dc2 1, dc2-dc3 2, a PoP link 5 or 10; every link inside a site 1):
    # dc1-dc3 sends 150 from 8 pods (18.75 per pod) through pod, spine, edge, the e-link to plane[k]/dev[2]
    # and a planes link to DC3. The metric is 5, versus 20 through a PoP. Each building's 75 divides
    # into 37.5 per e-link and per planes link.
    # dc1-dc2 sends 100 across 96 pod-rack pairs. A pod reaches an odd rack by edge[1], e11 or e21,
    # plane 1 or 3 and the hall's corresponding spine. Even racks use edge[2], e12 or e22 and planes 2
    # or 4. The metric is 5. Each building sends 4 × 6 × 100/96 = 25 to each parity along one e-link.
    # dc2-dc3 sends 100 from 12 racks (25/3 per rack) through a spine of the rack's parity, plane[k]/dev[2]
    # and a planes link, at metric 4. Each planes link takes 6 × (25/3) / 2 = 25.
    # Each e-link thus takes 37.5 + 25 = 62.5 of 100, and each planes link takes 62.5 of 75.
    # A pod's 31.25 splits over four spines, and loads on rack links stay below 50. Every demand
    # therefore delivers its full rate with zero path loss, capacity loss and excused traffic.
    document = yaml.safe_load((statement / "ladder.yaml").read_text())
    library = yaml.safe_load((statement / "ladder-library.yaml").read_text())
    document.pop("results")
    document.pop("requirements")
    document["questions"] = {"bare": document["questions"]["bare"]}
    document["questions"]["bare-loads"] = {
        **document["questions"]["bare"],
    }
    ladder = build_model(document, [library])
    for name in ("bare", "bare-loads"):
        request = ask(ladder, name)
        result = run(request, outputs=Outputs(edge_flows=True))
        answer = attach(ladder, request, result)
        assert result.q == Fraction(1, 2**20)
        study = answer.studies[0]
        rows = list(request.demands.rows)
        amounts = {
            ladder.demands.addresses[row]: [study.value(f, 0)[index] for f in AMOUNTS]
            for index, row in enumerate(rows)
        }
        assert amounts == {
            "base/dc1-dc2": [100, 100, 0, 0, 0],
            "base/dc1-dc3": [150, 150, 0, 0, 0],
            "base/dc2-dc3": [100, 100, 0, 0, 0],
        }
    # The engine places whole units of q. A pair's share and each even split round to a unit.
    # Each link gets at most 32 shares, each off by fewer than two units over its splits.
    # The load differs from 62.5 by fewer than 64 units and nothing flows back.
    q = Fraction(1, 2**20)
    for links in (
        ["dc1-dc2/e11", "dc1-dc2/e12", "dc1-dc2/e21", "dc1-dc2/e22"],
        "dc2-dc3/planes",
    ):
        picked = select(ladder, {"links": links}).rows
        forth, back = loads_by_end(answer.studies[0], 0, picked)[:2]
        assert len(forth) == 4
        assert all(abs(load - Fraction(125, 2)) < 64 * q for load in forth), forth
        assert all(load == 0 for load in back), back


def test_declared_pinned_policies_bind_again_after_a_partial_circuit_failure(tmp_path):
    path = _write(
        tmp_path,
        """
units: {resolution: 1}
physical: {p: {}, q: {}, cut: {ends: [p, q]}, spare: {ends: [p, q]}}
network:
  nodes: {a: {location: p}, b: {location: q}}
  links: {ab: {ends: [a, b], capacity: 8, via: {cut: 1, spare: 3}}}
domains: {net: {nodes: "**", forwarding: {routing: pinned, routes: {r: {nodes: [a, b]}}}}}
demands: {d: {source: a, destination: b, rate: 10}}
failures: {cut-one: {physical: cut}}
questions:
  fit:
    type: placement
    demands: d
    failures: cut-one
  flow:
    type: max_flow
    source: a
    destination: b
    failures: cut-one
""",
    )
    model = read_model(path)
    for question, field in (("fit", "delivered"), ("flow", "flow")):
        (study,) = run(ask(model, question), outputs=Outputs(edge_flows=True)).studies
        assert getattr(study, field)[:, 0].tolist() == [8, 6]
        assert study.from_a.ravel().tolist() == [8, 6]


@pytest.mark.parametrize(
    ("cut", "resolution"),
    [(False, 1), (True, 1), (False, "auto"), (True, "auto"), (True, "deep-auto")],
)
def test_subunit_model_capacity_refusal_names_its_origin(cut, resolution):
    deep = resolution == "deep-auto"
    model = build_model(
        {
            "units": {"resolution": "auto" if deep else resolution},
            "physical": {
                "X": {},
                "Y": {},
                "Z": {},
                "pa": {"ends": ["X", "Y"]},
                "pb": {"ends": ["X", "Y"]},
            },
            "network": {
                "nodes": {n: {"location": n.upper()} for n in "xyz"},
                "links": {
                    "direct": {
                        "ends": ["x", "y"],
                        "capacity": 10 if cut else 0.9,
                        "via": {"pa": 9999, "pb": 1} if deep else {"pa": 91, "pb": 9},
                    },
                    "xz": {"ends": ["x", "z"], "capacity": 100},
                    "zy": {"ends": ["z", "y"], "capacity": 100},
                },
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "x", "destination": "y", "rate": 5}},
            "failures": {
                "other": {"links": "xz"},
                "cut": (
                    {"physical": ["pa", "pb"], "any": 1}
                    if cut and resolution == 1
                    else {"physical": "pa"}
                ),
            },
            "questions": {
                "fit": {
                    "type": "placement",
                    "demands": "d",
                    "max_loss": 0,
                    **(
                        {"failures": ["other", "cut"] if resolution == 1 else "cut"}
                        if cut
                        else {}
                    ),
                }
            },
        }
    )
    request = ask(model, "fit")
    if resolution == 1 or deep:
        if cut and not deep:
            assert [study.name for study in request.studies] == ["other", "cut"]
        with pytest.raises(Refused, match="below one unit of the quantum") as refused:
            run(request)
        (issue,) = refused.value.refusals
        assert issue.elements == ("direct (x, y)",)
        assert issue.places[0].key_path == (
            ("failures", "cut") if cut else ("network", "links", "direct", "capacity")
        )
        if deep:
            assert issue.message == (
                "question 'fit', study 0, case 1 (down 'pa' in failure 'cut'): "
                "failure 'cut' leaves 0.001 on 'direct' (1 of 10000 circuits of 10), "
                "below one unit of the quantum 1/512 that auto chose from precision 0.001; "
                "write resolution: 0.0009765625 (1/1024) or finer, or a smaller precision; "
                "at resolution 0.0009765625 this capacity reads as 0.0009765625"
            )
        elif cut:
            assert issue.message == (
                "question 'fit', study 1, case 1 (down 'pa' in failure 'cut'): "
                "failure 'cut' leaves 0.9 on 'direct' (9 of 100 circuits of 10), "
                "below one unit of the quantum 1 (units.resolution); "
                "write resolution: 0.5 (1/2) or finer, or use auto; "
                "at resolution 0.5 this capacity reads as 0.5"
            )
        else:
            assert issue.message == (
                "capacity 0.9 on 'direct' is below one unit of the quantum 1 (units.resolution); "
                "write resolution: 0.5 (1/2) or finer, or use auto; "
                "at resolution 0.5 this capacity reads as 0.5"
            )
        return

    result = run(request)
    (study,) = result.studies
    assert result.q == (Fraction(1, 512) if cut else Fraction(1, 8192))
    assert study.delivered.tolist() == ([[2560], [460]] if cut else [[7372]])


@pytest.mark.parametrize("event", ["gray", "link-down", "node-down"])
def test_removed_or_dropped_directions_are_not_full(event):
    node_down = event == "node-down"
    gray = event == "gray"
    links = (
        {
            "xz": {"ends": ["x", "z"], "capacity": 10},
            "zy": {"ends": ["z", "y"], "capacity": 10},
            "xw": {"ends": ["x", "w"], "capacity": 10, "metric": 5},
            "wy": {"ends": ["w", "y"], "capacity": 10, "metric": 5},
        }
        if node_down
        else {
            "direct": {"ends": ["x", "y"], "capacity": 6 if gray else 10},
            "xz": {"ends": ["x", "z"], "capacity": 10},
            "zy": {"ends": ["z", "y"], "capacity": 10},
        }
    )
    rate = 4 if gray else 5
    initial = {"type": "placement", "demands": "d"}
    bounded = initial | {"failures": event, "max_utilization": 0.9}
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {
                    n: {"local_repair": False} for n in ("xyzw" if node_down else "xyz")
                },
                "links": links,
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "x", "destination": "y", "rate": rate}},
            "failures": {
                event: (
                    {"nodes": "z"}
                    if node_down
                    else {"links": "direct", "effect": "drop"}
                    if gray
                    else {"links": "direct"}
                )
            },
            "questions": {
                "p": initial,
                "fit": bounded if gray else bounded | {"forwarding": {"from": "p"}},
            },
        }
    )
    request = ask(model, "fit")
    result = run(request)
    (study,) = result.studies
    assert study.delivered.tolist() == [[rate], [0]]
    assert study.lost_path.tolist() == [[0], [rate]]
    assert study.fullest is not None
    latest = study.fullest[1]
    assert latest is not None
    wire, source = latest.edge
    assert (
        model.links.addresses[wire],
        model.nodes.addresses[source],
        latest.load,
        latest.capacity,
    ) == (("wy", "w", 0, 10) if node_down else ("xz", "x", 0, 10))
    assert attach(model, request, result).verdict == "held"


@pytest.mark.parametrize("prefix", ["", "/"])
def test_subunit_direction_refusal_names_the_sending_end_and_decimal(prefix):
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"x": {}, "y": {}},
                "links": {
                    "direct": {
                        "ends": ["x", "y"],
                        "capacity": {prefix + "x": 10, prefix + "y": 0.9},
                    }
                },
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "x", "destination": "y", "rate": 1}},
            "questions": {"fit": {"type": "placement", "demands": "d"}},
        }
    )
    with pytest.raises(Refused) as refused:
        prepare(ask(model, "fit"))
    (issue,) = refused.value.refusals
    assert issue.places[0].key_path == (
        "network",
        "links",
        "direct",
        "capacity",
        prefix + "y",
    )
    assert issue.elements == ("direct (x, y)",)
    assert issue.message == (
        "capacity 0.9 on 'direct' from 'y' is below one unit of the quantum 1 (units.resolution); "
        "write resolution: 0.5 (1/2) or finer, or use auto; "
        "at resolution 0.5 this capacity reads as 0.5"
    )


def test_suggested_resolution_is_a_model_number_and_fits_the_smallest_direction(
    tmp_path,
):
    source = """\
units: {resolution: 1}
network:
  nodes: {A: {}, B: {}, X: {}, Y: {}}
  links:
    ab: {ends: [A, B], capacity: 0.9}
    xy: {ends: [X, Y], capacity: {X: 0.3, Y: 0}}
domains: {net: {nodes: '**', forwarding: {routing: shortest_paths}}}
demands:
  large: {source: A, destination: B, rate: 1}
  small: {source: X, destination: Y, rate: 1}
questions: {fit: {type: placement, demands: '**'}}
"""
    path = _write(tmp_path, source)
    with pytest.raises(Refused) as refused:
        run(ask(read_model(path), "fit"), workers=1)
    (issue,) = refused.value.refusals
    assert issue.elements == ("xy (X, Y)",)
    assert issue.places[0].key_path == ("network", "links", "xy", "capacity", "X")
    assert issue.message == (
        "capacity 0.3 on 'xy' from 'X' is below one unit of the quantum 1 (units.resolution); "
        "write resolution: 0.25 (1/4) or finer, or use auto; "
        "at resolution 0.25 this capacity reads as 0.25"
    )
    (spelling,) = re.findall(r"write resolution: (\S+)", issue.message)
    path.write_text(source.replace("resolution: 1", f"resolution: {spelling}"))
    model = read_model(path)
    request = ask(model, "fit")
    result = run(request, workers=1)
    assert result.q == Fraction(1, 4)
    (study,) = attach(model, request, result).studies
    assert study.value("delivered", 0) == [Fraction(3, 4), Fraction(1, 4)]


@pytest.mark.parametrize("cut", [False, True])
def test_auto_range_refusal_does_not_suggest_impossible_quantum_or_precision(cut):
    model = build_model(
        {
            "physical": {
                "X": {},
                "Y": {},
                "gone": {"ends": ["X", "Y"]},
                "spare": {"ends": ["X", "Y"]},
            },
            "network": {
                "nodes": {
                    "A": {},
                    "B": {},
                    "X": {"location": "X"},
                    "Y": {"location": "Y"},
                },
                "links": {
                    "ab": {"ends": ["A", "B"], "capacity": 10**12},
                    "xy": {
                        "ends": ["X", "Y"],
                        "capacity": 0.000001 if cut else 0.000000001,
                        "via": {"gone": 19, "spare": 1},
                    },
                },
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "A", "destination": "B", "rate": 3}},
            "failures": {"cut": {"physical": "gone"}},
            "questions": {
                "fit": {
                    "type": "placement",
                    "demands": "d",
                    **({"failures": "cut"} if cut else {}),
                }
            },
        }
    )
    request = ask(model, "fit")
    if cut:
        report = prepare(request).units_report
        assert (report.limited_by, report.q) == ("range", Fraction(1, 2097152))
    with pytest.raises(Refused) as refused:
        run(request, workers=1)
    (issue,) = refused.value.refusals
    subject = (
        "question 'fit', study 0, case 1 (down 'gone' in failure 'cut'): "
        "failure 'cut' leaves 0.00000005 on 'xy' (1 of 20 circuits of 0.000001), "
        "below one unit of the quantum 1/2097152"
        if cut
        else "capacity 0.000000001 on 'xy' is below one unit of the quantum 1/4194304"
    )
    assert issue.message == (
        subject + " (auto coarsened it to fit the 2^62-unit range); "
        "a finer resolution would exceed the units range"
    )
