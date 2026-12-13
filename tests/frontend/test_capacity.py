"""The language's maximum flow routes by the network's declared metrics."""

import pytest
from netlab_model import ask, attach, build_model

import ngraph as ng
from ngraph import frontend


@pytest.mark.parametrize("costs", (False, True))
def test_max_flow_uses_declared_metrics_even_without_cost_distribution(costs):
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {n: {} for n in ("S", "X", "M", "T")},
                "links": {
                    "gate": {"ends": ["S", "X"], "capacity": 1},
                    "direct": {"ends": ["X", "T"], "capacity": 1, "metric": 9},
                    "hop1": {"ends": ["X", "M"], "capacity": 1},
                    "hop2": {"ends": ["M", "T"], "capacity": 1},
                },
            },
            "questions": {
                "flow": {"type": "max_flow", "source": "S", "destination": "T"}
            },
        }
    )
    request = ask(model, "flow")
    result = frontend.run(
        request, outputs=ng.Outputs(edge_flows=True, cost_distribution=costs), workers=1
    )
    (study,) = attach(model, request, result).studies
    assert study.value("flow", 0) == [1]
    assert result.studies[0].flow.tolist() == [[1]]
    links = model.links.rows(["gate", "direct", "hop1", "hop2"])
    senders = model.nodes.rows(["S", "X", "X", "M"])
    study = result.studies[0]
    values = []
    for link, sender in zip(links, senders, strict=True):
        i = request.network.link_rows.tolist().index(link)
        grid = study.from_a if request.network.a[i] == sender else study.from_b
        values.append(grid[0, 0, i])
    assert values == [1, 0, 1, 1]


def test_unseen_failure_delivers_the_installed_maximum_flow():
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {n: {} for n in ("A", "B", "T")},
                "links": {
                    "gate": {"ends": ["A", "B"], "capacity": 4},
                    "wire1": {"ends": ["B", "T"], "capacity": 4, "metric": 1},
                    "wire2": {"ends": ["B", "T"], "capacity": 4, "metric": 2},
                },
            },
            "failures": {"silent": {"links": "wire1", "effect": "drop"}},
            "questions": {
                "flow": {
                    "type": "max_flow",
                    "source": "A",
                    "destination": "T",
                    "failures": "silent",
                },
            },
        }
    )
    request = ask(model, "flow")
    result = frontend.run(request, outputs=ng.Outputs(drops_by_edge=True), workers=1)
    assert result.studies[0].flow.tolist() == [[4], [0]]
    assert result.native.requested.tolist() == [[-1]]
    assert result.native.edge_drops.tolist() == [[0]]
    study = attach(model, request, result).studies[0]
    (row,) = study.output("drops_by_edge", 1)
    assert row.value[0][1] == 4
