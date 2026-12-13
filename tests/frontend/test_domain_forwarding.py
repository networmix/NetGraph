"""NetLab-Model L-3 requests use the same forwarding as the Python API."""

from pathlib import Path

import netlab_model as nlm
import pytest
import yaml

import ngraph as ng
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.frontend import run
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.prepared import prepare as ng_prepare

# Copied verbatim from NetLab-Model dd24410, tests/data/directions.yaml.
_DIRECTIONS = Path(__file__).with_name("fixtures") / "directions.yaml"


def test_directions_file_and_native_sender_loads():
    model = nlm.read_model(_DIRECTIONS)
    request = nlm.ask(model, "fit")
    result = run(request, outputs=ng.Outputs(loads=True))
    study = result.studies[0]
    assert (study.offered[0] * result.q).tolist() == [150, 10, 50, 50]
    assert (study.delivered[0] * result.q).tolist() == [100, 0, 50, 50]
    assert (study.lost_path[0] * result.q).tolist() == [0, 10, 0, 0]
    loads = {}
    network = request.network
    for i, row in enumerate(network.link_rows):
        a, b = model.nodes.address((network.a[i], network.b[i]))
        loads[model.links.addresses[row]] = {
            a: study.from_a[0, i] * result.q,
            b: study.from_b[0, i] * result.q,
        }
    assert loads == {
        "sat-down": {"SAT": 100, "GW": 0},
        "te-asym": {"X": 50, "Y": 0},
        "xz": {"X": 0, "Z": 50},
        "zy": {"Y": 50, "Z": 0},
    }


def test_unmeshed_domain_file_builder_and_native(tmp_path: Path):
    document = {
        "network": {
            "nodes": {"s": {}, "t": {}},
            "links": {"st": {"ends": ["s", "t"], "capacity": 10}},
        },
        "domains": {
            "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
        },
        "demands": {
            "first": {"source": "s", "destination": "t", "rate": 6},
            "second": {"source": "s", "destination": "t", "rate": 6},
        },
        "questions": {"fit": {"type": "placement", "demands": "**"}},
        "units": {"resolution": 1},
    }
    path = tmp_path / "model.yaml"
    path.write_text(yaml.safe_dump(document, sort_keys=False))
    for model in (nlm.read_model(path), nlm.build_model(document)):
        request = nlm.ask(model, "fit")
        result = run(request, outputs=ng.Outputs(loads=True))
        assert result.q == 1
        assert result.studies[0].delivered[0].tolist() == [5, 5]
    net = Network(("s", "t"), (0,), (1,), (10,), (1,))
    flow = ng.Flow((0,), (1,))
    for label in (None, "net"):
        forwarding = ng.ForwardingModel(ng.ShortestPaths(), name=label)
        loads = tuple(Demand(name, 6, flow, forwarding) for name in ("first", "second"))
        p = ng_prepare(net, demands={"fit": loads}, units=UnitsSettings(1))
        native = PlacementQuery("fit").run(p, workers=1)
        assert native.delivered[0].tolist() == [5, 5]


@pytest.mark.parametrize(("admission", "first_load"), [("none", 10), ("controlled", 5)])
def test_mesh_admission_agrees_through_file_builder_and_native(
    tmp_path, admission, first_load
):
    document = {
        "units": {"resolution": 1},
        "network": {
            "nodes": {"S": {}, "M": {}, "T": {}},
            "links": {
                "sm": {"ends": ["S", "M"], "capacity": 10},
                "mt": {"ends": ["M", "T"], "capacity": 5},
            },
        },
        "domains": {
            "net": {
                "nodes": "**",
                "meshes": {
                    "m": {
                        "demands": "d",
                        "routing": "centralized_te",
                        "count": 1,
                        "admission": admission,
                    },
                },
            },
        },
        "demands": {"d": {"source": "S", "destination": "T", "rate": 15}},
        "questions": {
            "fit": {
                "type": "placement",
                "demands": "d",
            }
        },
    }
    path = tmp_path / "mesh.yaml"
    path.write_text(yaml.safe_dump(document, sort_keys=False))
    expected = (
        5,
        {("sm", "S"): first_load, ("sm", "M"): 0, ("mt", "M"): 5, ("mt", "T"): 0},
    )
    for model in (nlm.read_model(path), nlm.build_model(document)):
        request = nlm.ask(model, "fit")
        result = run(request, outputs=ng.Outputs(loads=True))
        (study,) = nlm.attach(model, request, result).studies
        rows = model.links.rows(("sm", "mt"))
        loads = {
            (model.links.addresses[row], model.nodes.addresses[sender]): amount
            for row, directions in zip(rows, study.loads(0, rows), strict=True)
            for sender, amount in directions.items()
        }
        assert (study.value("delivered", 0)[0], loads) == expected

    network = Network(("S", "M", "T"), (0, 1), (1, 2), (10, 5), (1, 1))
    mesh = ng.Mesh("net/m", 1, ng.CentralizedTE("optimized"), admission=admission)
    demand = Demand("d", 15, ng.Flow((0,), (2,)), mesh)
    bound = ng_prepare(network, demands={"fit": (demand,)}, units=UnitsSettings(1))
    placed = PlacementQuery("fit").run(
        bound, workers=1, outputs=ng.Outputs(edge_flows=True)
    )
    loads = {
        (label, network.node_names[sender]): amount
        for i, (label, senders) in enumerate((("sm", (0, 1)), ("mt", (1, 2))))
        for sender, amount in zip(
            senders, placed.outputs.edge_flows.links[0, 0, i], strict=True
        )
    }
    assert (placed.delivered[0, 0], loads) == expected


def test_distributed_mesh_up_to_refused_at_the_authored_count():
    document = {
        "network": {
            "nodes": {"s": {}, "t": {}},
            "links": {"st": {"ends": ["s", "t"], "capacity": 10}},
        },
        "domains": {
            "net": {
                "nodes": "**",
                "meshes": {
                    "dte": {
                        "routing": "distributed_te",
                        "demands": "d",
                        "count": {"up_to": 2},
                    },
                },
            }
        },
        "demands": {"d": {"source": "s", "destination": "t", "rate": 10}},
        "questions": {"fit": {"type": "placement", "demands": "d"}},
        "units": {"resolution": 1},
    }
    request = nlm.ask(nlm.build_model(document), "fit")
    with pytest.raises(nlm.Refused) as err:
        run(request)
    (refusal,) = err.value.refusals
    assert "CentralizedTE only; write an exact count" in refusal.message
    assert refusal.places[0].key_path == ("domains", "net", "meshes", "dte", "count")
    document["domains"]["net"]["meshes"]["dte"]["count"] = 2
    exact = run(nlm.ask(nlm.build_model(document), "fit"))
    assert exact.studies[0].delivered[0].tolist() == [10]
