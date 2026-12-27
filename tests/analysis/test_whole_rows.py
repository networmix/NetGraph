"""Rows on LSPs that cross no overfull link are counted without a description of each LSP."""

import random

import numpy as np
import pytest

import ngraph as ng
from ngraph._errors import InputError
from ngraph.analysis import meshes
from ngraph.analysis.cases import Case
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.analysis.test_mesh_rounds import _random_question
from tests.prepared import prepare

BRIEF = ng.Outputs(loads=True, residual=True, edge_flows=True, drops_by_edge=True)
FULL = ng.Outputs(
    loads=True,
    residual=True,
    edge_flows=True,
    drops_by_edge=True,
    by_source=True,
    by_tunnel=True,
)
# Two separate links and a node T that both lead to.
NET = Network(("A", "B", "T"), (0, 1), (2, 2), (10, 10), (1, 1))


def _mesh(name="gold", routing=None):
    routing = routing or ng.CentralizedTE("equal")
    return ng.Mesh(name, 2, routing, admission="none")


def _demand(name, rate, sources, forwarding, targets=(2,)):
    return Demand(name, rate, ng.Flow(sources, targets), forwarding)


def _run(net, demands, outputs, *cuts):
    p = prepare(net, demands={"d": tuple(demands)}, units=UnitsSettings(1))
    cases = (Case(links=cuts),)
    return PlacementQuery("d").run(p, cases=cases, outputs=outputs, workers=1)


def _amounts(result):
    out = result.outputs
    return [
        *(
            getattr(result, name).tolist()
            for name in ("admitted", "delivered", "source_drops", "edge_drops")
        ),
        *(x.tolist() for x in (out.loads, out.residual.links, out.edge_flows.links)),
        out.drops_by_edge.tolist(),
    ]


def _shared(monkeypatch, demands, outputs=BRIEF):
    """The answer, and the rows that went through the loss rule each time."""
    calls = []
    deliver = meshes.deliver

    def spy(topology, replays, *args, **options):
        calls.append(len(replays))
        return deliver(topology, replays, *args, **options)

    monkeypatch.setattr(meshes, "deliver", spy)
    return _run(NET, demands, outputs), calls


def test_only_rows_over_a_full_link_are_shared(monkeypatch):
    mesh = _mesh()
    demands = (
        _demand("a", 9, (0,), mesh),
        _demand("b", 8, (1,), mesh),
        _demand("c", 6, (1,), mesh),
    )
    result, calls = _shared(monkeypatch, demands)
    assert calls == [2]
    assert result.delivered[0, 0] == 9
    assert result.delivered[0, 1:].sum() == 10
    assert result.outputs.edge_flows.links[0, 0].tolist() == [[9, 0], [0, 0]]
    assert result.outputs.residual.links[0, 0].tolist() == [[1, 10], [0, 10]]


def test_a_link_that_is_exactly_full_loses_nothing(monkeypatch):
    result, calls = _shared(monkeypatch, [_demand("a", 10, (0,), _mesh())])
    assert (calls, result.delivered.tolist()) == ([], [[10]])


def test_a_row_without_an_lsp_is_lost_at_its_source(monkeypatch):
    net = Network(("A", "B", "T"), (0,), (2,), (10,), (1,))
    calls = []
    monkeypatch.setattr(meshes, "deliver", lambda *args, **kw: calls.append(args))
    result = _run(net, [_demand("b", 5, (1,), _mesh())], BRIEF)
    assert (calls, result.source_drops.tolist()) == ([], [[5]])


def test_readings_by_lsp_take_every_row_through_the_loss_rule(monkeypatch):
    demands = [_demand("a", 9, (0,), _mesh()), _demand("b", 3, (1,), _mesh())]
    result, calls = _shared(monkeypatch, demands, FULL)
    assert calls == [2]
    assert [[lsp.delivered for lsp in row] for row in result.outputs.by_tunnel[0]] == [
        [5, 4],
        [2, 1],
    ]


def test_ordinary_traffic_takes_every_row_of_its_priority_through_it(monkeypatch):
    plain = ng.ForwardingModel(ng.ShortestPaths(), admission="none")
    demands = [_demand("a", 9, (0,), _mesh()), _demand("b", 3, (1,), plain)]
    result, calls = _shared(monkeypatch, demands)
    # The first time counts what the mesh leaves to the ordinary row.
    assert calls == [1, 2]
    assert result.delivered.tolist() == [[9, 3]]


def _changed(demand, kind, nodes, rng):
    """The same demand without admission control, on LSPs of the given kind."""
    flow, model = demand.flows, demand.forwarding
    if not isinstance(model, ng.Mesh):
        plain = ng.ForwardingModel(model.routing, name=model.name, admission="none")
        return flow, plain
    free = [i for i in range(nodes) if i not in flow.sources + flow.destinations]
    if kind == "shared heads":
        flow = ng.Flow((*flow.sources, rng.choice(free)), flow.destinations)
    elif kind == "choice of tail":
        flow = ng.Flow(flow.sources, (*flow.destinations, rng.choice(free)))
    if kind == "reserving":
        routing, up_to = ng.DistributedTE(), False
    else:
        routing, up_to = model.routing, model.up_to
    return flow, ng.Mesh(
        model.name, model.count, routing, up_to=up_to, admission="none"
    )


@pytest.mark.parametrize(
    "kind", ["one pair", "reserving", "shared heads", "choice of tail"]
)
def test_amounts_do_not_depend_on_the_readings(kind):
    lossy = whole = 0
    for seed in range(120):
        rng = random.Random(seed)
        network, _, demands = _random_question(rng)
        nodes = len(network.node_names)
        demands = [
            Demand(d.id, d.rate, *_changed(d, kind, nodes, rng), priority=d.priority)
            for d in demands
        ]
        for cuts in ((), *((i,) for i in range(len(network.link_source)))):
            answers = []
            for outputs in (BRIEF, FULL):
                try:
                    result = _run(network, demands, outputs, *cuts)
                except InputError as refused:
                    answers.append(str(refused))
                else:
                    answers.append(_amounts(result))
                    lossy += np.count_nonzero(result.edge_drops)
                    whole += np.count_nonzero(result.edge_drops == 0)
            assert answers[0] == answers[1], (seed, cuts)
    assert min(lossy, whole) > 500
