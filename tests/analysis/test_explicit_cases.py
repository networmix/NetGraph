"""Caller-ordered exclusion cases on one plain or pooled preparation."""

from dataclasses import replace
from pickle import dumps, loads
from unittest.mock import Mock

import pytest

from ngraph import (
    Case,
    DirectedLink,
    Flow,
    ForwardingModel,
    InputError,
    InputTypeError,
    Outputs,
    ShortestPaths,
    SyntheticIngress,
    UnitRangeError,
)
from ngraph.analysis import capacity as capacity_module
from ngraph.analysis import placement
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import OPTIMIZED
from tests.prepared import prepare, prepare_network


@pytest.fixture
def parallel():
    net = Network(("A", "B"), (0, 0), (1, 1), (2, 10), (1, 1))
    row = Demand("d", 0, Flow((0,), (1,)), ForwardingModel(ShortestPaths()))
    return prepare(net, demands={"d": (row,)}, units=UnitsSettings(1))


def capacity_query(**fields):
    return CapacityQuery((Flow((0,), (1,)),), OPTIMIZED, **fields)


def test_capacity_order_direction_and_mask_composition(parallel):
    small, large = range(len(parallel.network.link_source))
    excluded = [large]
    requested = [Case(links=excluded), Case(), Case(links=[small])]
    query = capacity_query()
    excluded.clear()
    cases = tuple(requested)
    analysis = query.run(
        parallel,
        cases=requested,
        workers=1,
        outputs=Outputs(
            edge_flows=True, residual=True, min_cut=True, cost_distribution=True
        ),
    )
    requested.clear()
    assert analysis.workers == 1
    assert analysis.cases == cases
    assert analysis.delivered[:, 0].tolist() == [2, 12, 10]
    for i, flows in enumerate(((2, 0), (2, 10), (0, 10))):
        assert analysis.outputs.edge_flows.links[i, 0].tolist() == [
            [units, 0] for units in flows
        ]
        assert sum(
            parallel.network.link_capacity[edge.link, 0]
            for edge in analysis.outputs.min_cut[i, 0]
        ) == sum(flows)
        assert [
            (b.marginal_cost, b.units)
            for b in analysis.outputs.cost_distribution[i, 0].bins
        ] == [(1, sum(flows))]

    directed = Case(edges=[DirectedLink(large, 0)])
    cases = (directed, directed, Case(nodes=[0]))
    masked = query.run(parallel, cases=cases)
    assert masked.delivered[:, 0].tolist() == [2, 2, 0]
    assert masked.cases == cases
    reverse = replace(query, pairs=(Flow((1,), (0,)),)).run(parallel, cases=cases)
    assert reverse.delivered[:, 0].tolist() == [12, 12, 0]
    disabled = prepare_network(
        Network(("A", "B"), (0, 0), (1, 1), (2, 10), (1, 1)),
        excluded_links=(1,),
    )
    assert query.run(disabled, cases=(Case(links=[small]),)).delivered.tolist() == [[0]]


@pytest.mark.parametrize("with_healthy", [False, True])
def test_one_installation_replays_in_caller_order_without_creating_policies(
    with_healthy, monkeypatch
):
    net = Network(("A", "B"), (0, 0), (1, 1), (2, 10), (2, 1))
    row = Demand("d", 2, Flow((0,), (1,)), ForwardingModel(ShortestPaths()))
    p = prepare(net, demands={"d": (row,)}, units=UnitsSettings(1))
    outage = Case(links=(1,))
    asked = (outage, Case(), outage, Case()) if with_healthy else (outage, outage)
    query = PlacementQuery("d")
    computed = query.run(p, cases=asked, workers=2)
    assert computed.cases == asked
    assert computed.delivered.tolist() == [[2]] * len(asked)
    source = query.run(p, outputs=Outputs(forwarding=True))
    f = source.outputs.forwarding[0]
    forbidden = Mock(side_effect=AssertionError("replay constructed a policy"))
    monkeypatch.setattr(placement.ngc, "FlowPolicy", forbidden)
    replayed = f._run(cases=asked, workers=2)
    assert replayed.cases == asked
    assert replayed.delivered.tolist() == (
        [[0], [2], [0], [2]] if with_healthy else [[0], [0]]
    )
    forbidden.assert_not_called()


@pytest.mark.parametrize("kind", ["capacity", "placement"])
def test_refuse_at_the_first_path_before_solving(kind, parallel, monkeypatch):
    bound = "d"
    analyse, module, solver = {
        "capacity": (
            lambda p, cases: capacity_query().run(p, cases=cases),
            capacity_module,
            "evaluate",
        ),
        "placement": (
            lambda p, cases: PlacementQuery(bound).run(p, cases=cases, workers=2),
            placement,
            "_compute_case",
        ),
    }[kind]
    missing = 2
    bad_type = "invalid"
    refusals = [
        (bad_type, InputTypeError, (), bad_type),
        ([Case(), bad_type], InputTypeError, (1,), bad_type),
        ([Case(links=bad_type)], InputTypeError, (0, "links"), bad_type),
        (
            [Case(nodes=[0], links=[bad_type])],
            InputTypeError,
            (0, "links", 0),
            bad_type,
        ),
        (
            [Case(links=[missing]), Case(edges=[bad_type])],
            InputError,
            (0, "links", 0),
            missing,
        ),
        ([Case(), Case(links=[missing])], InputError, (1, "links", 0), missing),
        (
            [Case(edges=[DirectedLink(missing, 0)])],
            InputError,
            (0, "edges", 0, "link"),
            missing,
        ),
        (
            [Case(edges=[SyntheticIngress(missing, 0)])],
            InputTypeError,
            (0, "edges", 0),
            SyntheticIngress(missing, 0),
        ),
    ]
    with monkeypatch.context() as context:
        forbidden = Mock(side_effect=AssertionError("a solver started"))
        context.setattr(module, solver, forbidden)
        if kind == "placement":
            context.setattr(module, "schedule_cases", forbidden)
        for cases, error_type, path, value in refusals:
            with pytest.raises(error_type) as error:
                analyse(parallel, cases)
            assert type(error.value) is error_type
            assert error.value.path == ("cases", *path)
            assert error.value.reason and error.value.value == value
        assert analyse(parallel, ()).cases == ()
        forbidden.assert_not_called()
    assert len(analyse(parallel, (Case(),)).cases) == 1


def test_shared_offer_range_precedes_case_references(parallel):
    with pytest.raises(UnitRangeError) as error:
        capacity_query(offer=2**62).run(parallel, cases=[Case(links=[2])])
    assert error.value.path == ("query", "offer")
    assert error.value.units == 2**62


@pytest.mark.parametrize("error_type", [InputError, InputTypeError])
def test_input_refusals_preserve_diagnostics_through_pickle(error_type):
    original = error_type(("cases", 1, "links", 2), "invalid link", [12])
    restored = loads(dumps(original))
    assert type(restored) is error_type
    assert restored.path == original.path
    assert restored.reason == original.reason
    assert restored.value == original.value
    assert str(restored) == str(original)
