"""Case coordinates of optional outputs on a fully discarded placement roster."""

import pytest
from netlab_model import DenseReading, DirectedEdge, ask, attach, build_model

from ngraph import Outputs, Termination
from ngraph.frontend import run
from tests.frontend.readings import loads_by_end
from tests.prepared import prepare_request as prepare


def test_capacity_uses_model_rows_and_keeps_pairwise_diagonals():
    model = build_model(
        {
            "units": {"resolution": 1},
            "physical": {
                "P1": {},
                "P2": {},
                "pa": {"ends": ["P1", "P2"]},
                "pb": {"ends": ["P1", "P2"]},
            },
            "network": {
                "nodes": {
                    "A": {"nodes": {"b": {}}},
                    "A-z": {"location": "P1"},
                    "T": {"location": "P2"},
                },
                "links": {
                    "first": {"ends": ["A/b", "T"], "capacity": 2},
                    "second": {
                        "ends": ["A-z", "T"],
                        "capacity": 14,
                        "via": {"pa": 1, "pb": 6},
                    },
                },
            },
            "failures": {"reduce": {"physical": "pa"}},
            "questions": {
                "pairs": {
                    "type": "max_flow",
                    "source": ["A/b", "A-z", "T"],
                    "destination": "T",
                    "mode": "pairwise",
                    "failures": "reduce",
                },
                "shared": {
                    "type": "max_flow",
                    "source": ["A/b", "A-z"],
                    "destination": "T",
                    "mode": "combine",
                },
            },
        }
    )
    request = ask(model, "pairs")
    value = run(request, outputs=Outputs(edge_flows=True))
    topology = prepare(request)._topology
    assert topology.node_names == ("A/b", "A-z", "T")
    assert [pair.sources for pair in value.native.rows] == [(0,), (1,), (2,)]
    (study,) = attach(model, request, value).studies
    assert study.pairs == ((("A/b",), ("T",)), (("A-z",), ("T",)), (("T",), ("T",)))
    assert study.value("flow", 0) == [2, 14, 0]
    assert value.studies[0].from_a[0].tolist() == [[2, 0], [0, 14], [0, 0]]
    assert study.value("flow", 1) == [2, 12, 0]
    assert value.studies[0].from_a[1].tolist() == [[2, 0], [0, 12], [0, 0]]
    assert value.native.termination[0, -1] == Termination.NOT_RUN
    shared = run(ask(model, "shared")).native
    (pair,) = shared.rows
    assert (pair.sources, pair.destinations) == ((0, 1), (2,))
    assert not shared.ingress  # Authored max_flow uses uncounted centralized TE.
    assert shared.delivered.tolist() == [[16]]


def test_grouped_capacity_keeps_group_order_and_pair_loads_in_each_case():
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {
                    "a": {"attrs": {"site": "A", "rack": 10}},
                    "b": {"attrs": {"site": "A", "rack": 2}},
                    "t": {"attrs": {"site": "B", "rack": 3}},
                },
                "links": {
                    "high": {"ends": ["a", "t"], "capacity": 10},
                    "low": {"ends": ["b", "t"], "capacity": 2},
                },
            },
            "failures": {"cut": {"links": "low"}},
            "questions": {
                f"by_{field}": {
                    "type": "max_flow",
                    "mode": "combine",
                    "source": {"nodes": ["a", "b"], "group_by": f"attrs.{field}"},
                    "destination": {"nodes": "t", "group_by": f"attrs.{field}"},
                    "group_mode": "group_pairwise",
                    "failures": "cut",
                }
                for field in ("site", "rack")
            },
        }
    )
    site = ask(model, "by_site")
    (by_site,) = attach(model, site, run(site)).studies
    assert by_site.pairs == ((("a", "b"), ("t",)),)
    assert by_site.value("flow", 0) == [12]
    assert by_site.value("flow", 1) == [10]

    rack = ask(model, "by_rack")
    result = run(rack, outputs=Outputs(edge_flows=True))
    assert [pair.sources for pair in result.native.rows] == [(1,), (0,)]
    (by_rack,) = attach(model, rack, result).studies
    assert by_rack.pairs == ((("b",), ("t",)), (("a",), ("t",)))
    assert by_rack.value("flow", 0) == [2, 10]
    assert by_rack.value("flow", 1) == [0, 10]
    rows = model.links.rows(["high", "low"])
    assert loads_by_end(by_rack, 0, rows, pair=0) == ([0, 2], [0, 0])
    assert loads_by_end(by_rack, 0, rows, pair=1) == ([10, 0], [0, 0])
    assert loads_by_end(by_rack, 1, rows, pair=0) == ([0, 0], [0, 0])
    assert loads_by_end(by_rack, 1, rows, pair=1) == ([10, 0], [0, 0])


def test_residual_of_an_empty_roster_uses_each_failure_mask():
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"a": {}, "b": {}, "c": {}},
                "links": {
                    "ab": {"ends": ["a", "b"], "capacity": 5},
                    "ac": {"ends": ["a", "c"], "capacity": 8},
                },
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"self": {"source": "a", "destination": "a", "rate": 4}},
            "failures": {"any_wire": {"links": "**", "any": 1}},
            "questions": {
                "fit": {
                    "type": "placement",
                    "demands": "self",
                    "failures": "any_wire",
                }
            },
        }
    )
    request = ask(model, "fit")
    (study,) = attach(
        model, request, run(request, outputs=Outputs(residual=True, min_cut=True))
    ).studies
    assert study.discard_reasons == ("self_pair",)
    for case, row in enumerate(([5, 8], [0, 8], [5, 0])):
        residual = study.output("residual", case)
        assert isinstance(residual, DenseReading)
        assert residual.link_rows == (0, 1)
        assert residual.values.tolist() == [row, row]
        with pytest.raises(ValueError, match="WRITEABLE"):
            residual.values.setflags(write=True)
        assert study.output("min_cut", case) == ()
        assert study.output("edge_reservations", case) is None


def test_batches_publish_the_amount_and_residual_of_each_case(monkeypatch):
    from ngraph.frontend import _placement_reader

    monkeypatch.setattr(_placement_reader, "_PLACEMENT_CHUNK", 2)
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"a": {}, "b": {}},
                "links": {
                    f"w{i}": {"ends": ["a", "b"], "capacity": i} for i in range(1, 5)
                },
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "centralized_te"}}
            },
            "demands": {"d": {"source": "a", "destination": "b", "rate": 10}},
            "failures": {"cut": {"links": "**", "any": 1}},
            "questions": {
                "place": {
                    "type": "placement",
                    "demands": "d",
                    "failures": "cut",
                },
                "capacity": {
                    "type": "max_flow",
                    "source": "a",
                    "destination": "b",
                    "failures": "cut",
                },
            },
        }
    )
    for question, quantity in (("place", "delivered"), ("capacity", "flow")):
        request = ask(model, question)
        result = run(request, outputs=Outputs(residual=True, edge_flows=True))
        (study,) = attach(model, request, result).studies
        (raw,) = result.studies
        assert len(raw.status) == 5
        for array in (getattr(raw, quantity), raw.from_a, raw.from_b):
            with pytest.raises(ValueError, match="WRITEABLE"):
                array.setflags(write=True)
        for case, delivered in enumerate((10, 9, 8, 7, 6)):
            assert study.value(quantity, case) == [delivered]
            residual = study.output("residual", case)
            (row,) = residual
            assert (row.position, row.expansion) == (0, 0)
            residual = row.value
            assert isinstance(residual, DenseReading)
            assert residual.link_rows == (0, 1, 2, 3)
            reverse = [0 if i == case else i for i in range(1, 5)]
            assert residual.values.tolist() == [[0] * 4, reverse]


def test_max_flow_residual_masks_the_failed_link_when_a_drain_raises_its_metric():
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"a": {}, "b": {}},
                "links": {
                    "thin": {"ends": ["a", "b"], "capacity": 2, "metric": 1},
                    "wide": {"ends": ["a", "b"], "capacity": 9, "metric": 3},
                },
            },
            "domains": {
                "net": {
                    "nodes": "**",
                    "forwarding": {"routing": "shortest_paths"},
                    "drain": {"soft": {"metric": 8}, "hard": "exclude"},
                }
            },
            "failures": {"cut": {"links": "thin"}},
            "maintenance": {
                "work": {"select": {"links": "thin"}, "phases": [{"drain": "soft"}]}
            },
            "questions": {
                "most": {
                    "type": "max_flow",
                    "source": "a",
                    "destination": "b",
                    "failures": "cut",
                    "maintenance": ["work"],
                }
            },
        }
    )
    request = ask(model, "most")
    result = run(request, outputs=Outputs(residual=True))
    # The flow fills both links from a to b. A failed link has nothing left.
    whole, without_thin = [[0, 0], [2, 9]], [[0, 0], [0, 9]]
    for study in attach(model, request, result).studies:
        for case, expected in enumerate((whole, without_thin)):
            (row,) = study.output("residual", case)
            assert row.value.values.tolist() == expected


def test_residual_of_placed_demand_masks_zero_and_failed_links_in_rows():
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"a": {}, "b": {}, "c": {}},
                "links": {
                    "ab": {"ends": ["a", "b"], "capacity": 5},
                    "ac": {"ends": ["a", "c"], "capacity": 8},
                    "bc": {"ends": ["b", "c"], "capacity": 0},
                },
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "a", "destination": "b", "rate": 4}},
            "failures": {"cut": {"links": "ab"}},
            "questions": {
                "fit": {
                    "type": "placement",
                    "demands": "d",
                    "failures": "cut",
                },
            },
        }
    )
    request = ask(model, "fit")
    result = run(request, outputs=Outputs(residual=True))
    (study,) = attach(model, request, result).studies
    for case, expected in enumerate(([[1, 8, 0], [5, 8, 0]], [[0, 8, 0], [0, 8, 0]])):
        (row,) = study.output("residual", case)
        assert (row.position, row.expansion) == (0, 0)
        dense = row.value
        assert dense.values.tolist() == expected
        with pytest.raises(ValueError):
            dense.values.setflags(write=True)
    assert result.native.outputs.residual.links[0, 0].tolist() == [
        [1, 5],
        [8, 8],
        [0, 0],
    ]


def test_details_read_model_addresses():
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"A": {}, "T|": {}},
                "links": {"wire": {"ends": ["A", "T|"], "capacity": 5}},
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "A", "destination": "T|", "rate": 3}},
            "questions": {
                "fit": {
                    "type": "placement",
                    "demands": "d",
                }
            },
        }
    )
    request = ask(model, "fit")
    result = run(request, outputs=Outputs(by_source=True))
    (study,) = attach(model, request, result).studies
    (detail,) = study.output("by_source", 0)
    (source,) = detail.value
    assert model.nodes.addresses[source.source.node] == "A"
    (row,) = result.native.rows
    assert tuple(
        result.native._prepared.network.node_names[i] for i in row.flow.destinations
    ) == ("T|",)


def test_zero_capacity_wire_is_masked_in_network_order():
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {name: {} for name in ("a", "b", "y", "z")},
                "links": {
                    "a1": {"ends": ["z", "y"], "capacity": 0},
                    "b1": {"ends": ["a", "b"], "capacity": 2},
                    "c1": {"ends": ["b", "y"], "capacity": 2},
                    "c2": {"ends": ["a", "z"], "capacity": 5},
                },
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "a", "destination": "y", "rate": 4}},
            "questions": {
                "fit": {
                    "type": "placement",
                    "demands": "d",
                }
            },
        }
    )
    request = ask(model, "fit")
    assert list(model.links.address(request.network.link_rows)) == [
        "a1",
        "b1",
        "c1",
        "c2",
    ]
    (study,) = attach(model, request, run(request, outputs=Outputs(loads=True))).studies
    assert study.value("delivered", 0) == [2]
    assert loads_by_end(study, 0, request.network.link_rows) == (
        [0, 2, 2, 0],
        [0, 0, 0, 0],
    )


def test_circuit_cases_keep_one_preparation_and_publish_empty_roster_residual(
    monkeypatch,
):
    from ngraph.frontend import _bridge, _placement_reader

    model = build_model(
        {
            "units": {"resolution": 1},
            "physical": {
                "p": {},
                "q": {},
                **{name: {"ends": ["p", "q"]} for name in ("left", "right", "spare")},
            },
            "network": {
                "nodes": {"a": {"location": "p"}, "b": {"location": "q"}},
                "links": {
                    "ab": {
                        "ends": ["a", "b"],
                        "capacity": 8,
                        "via": {"left": 1, "right": 1, "spare": 2},
                    },
                },
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"self": {"source": "a", "destination": "a", "rate": 4}},
            "failures": {"two": {"physical": ["left", "right"], "any": "all"}},
            "questions": {
                "fit": {
                    "type": "placement",
                    "demands": "self",
                    "failures": "two",
                }
            },
        }
    )
    prepare = _bridge._prepare
    preparations = []

    def track(request, **options):
        prepared = prepare(request, **options)
        preparations.append(prepared[0])
        return prepared

    monkeypatch.setattr(_bridge, "_prepare", track)

    def no_grid(*args):
        pytest.fail("the empty-roster residual should read the native snapshot")

    monkeypatch.setattr(_placement_reader, "_capacity_grid", no_grid)
    request = ask(model, "fit")
    assert len(request.studies[0].cases.circuits[1]) == 2
    result = run(request, outputs=Outputs(residual=True, loads=True))
    assert preparations == [result.native._prepared]
    (study,) = attach(model, request, result).studies
    assert study.discard_reasons == ("self_pair",)
    for index, expected in enumerate((8, 4)):
        residual = study.output("residual", index)
        assert isinstance(residual, DenseReading)
        assert residual.values.tolist() == [[expected], [expected]]


def test_max_flow_boundary_of_a_drained_source_is_empty_when_a_failure_drops():
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"a": {}, "b": {}, "z": {}},
                "links": {
                    "az": {"ends": ["a", "z"], "capacity": 4},
                    "bz": {"ends": ["b", "z"], "capacity": 4},
                },
            },
            "domains": {
                "net": {
                    "nodes": "**",
                    "forwarding": {"routing": "shortest_paths"},
                    "drain": {"hard": "exclude"},
                }
            },
            "failures": {"loss": {"nodes": "b", "effect": "drop"}},
            "maintenance": {
                "work": {"select": {"nodes": "a"}, "phases": [{"drain": "hard"}]}
            },
            "questions": {
                "q": {
                    "type": "max_flow",
                    "source": "a",
                    "destination": "z",
                    "failures": "loss",
                    "maintenance": ["work"],
                }
            },
        }
    )
    request = ask(model, "q")
    result = run(request, outputs=Outputs(saturated_boundary_edges=True))
    readings = [
        (study.value("flow", case), row.value)
        for study in attach(model, request, result).studies
        for case in range(len(study.cases.causes))
        for row in study.output("saturated_boundary_edges", case)
    ]
    # The healthy network and the lost `b`, then the same two during the work.
    full = (DirectedEdge(0, 0),)
    assert readings == [([4], full), ([4], full), ([0], ()), ([0], ())]
