"""Refusal boundaries for controller groups, native outcomes and pooled ranges."""

import netlab_model as nm
import pytest

import ngraph as ng
from ngraph import frontend
from ngraph.analysis import capacity, placement
from ngraph.analysis.capacity import CapacityQuery, _run_capacity
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.frontend.test_t10_review import _model
from tests.prepared import prepare as ng_prepare
from tests.prepared import prepare_request


def _controller_request(groups):
    doc = _model({"ab": 10, "ac": 10, "bd": 10, "cd": 10}, rate=4)
    doc["domains"]["net"]["forwarding"] = {
        "routing": "wcmp_controller",
        "scope": "group",
        "igp_domain": {"nodes": ["B", "C"]},
        "bgp_edge": {"nodes": ["A", "D"]},
        "forwarding_groups": groups,
    }
    doc["questions"] = {"fit": {"type": "placement", "demands": "d"}}
    return nm.ask(nm.build_model(doc), "fit")


@pytest.mark.parametrize("role", ["missing", "unused"])
def test_controller_refusal_names_the_authored_group(role):
    correct = {"branch": {"router": "A", "groups": [{"link": "ab"}, {"link": "ac"}]}}
    fit = _controller_request(correct)
    result = frontend.run(fit)
    assert int(result.studies[0].delivered[0, 0]) * result.q == 4
    if role == "missing":
        bad = {"branch": {"router": "A", "groups": [{"link": "ab"}]}}
        name = "branch"
    else:
        bad = {
            **correct,
            "unused": {"router": "D", "groups": [{"link": "bd"}, {"link": "cd"}]},
        }
        name = "unused"
    request = _controller_request(bad)
    for entry in prepare_request, frontend.run:
        with pytest.raises(nm.Refused) as refused:
            entry(request)
        (issue,) = refused.value.refusals
        assert issue.rule == "engine-refused" and isinstance(
            refused.value.__cause__, ng.InputError
        )
        assert issue.places[0].key_path == (
            "domains",
            "net",
            "forwarding",
            "forwarding_groups",
            name,
        )


@pytest.mark.parametrize(
    ("module", "site", "question"),
    [(placement, "_entries", "fit"), (capacity, "_case_pairs", "flow")],
    ids=["placement-setup", "capacity-case"],
)
def test_python_fault_with_native_outcome_text_propagates(
    module, site, question, monkeypatch
):
    doc = _model({"ad": 17})
    doc["questions"] = {
        "fit": {"type": "placement", "demands": "d"},
        "flow": {"type": "max_flow", "source": "A", "destination": "D"},
    }
    request = nm.ask(nm.build_model(doc), question)
    error = ValueError(
        "lossy forwarding iteration did not reach a fixed point within the round limit"
    )

    def unexpected(*args, **kwargs):
        raise error

    monkeypatch.setattr(module, site, unexpected)
    with pytest.raises(ValueError) as caught:
        frontend.run(request)
    assert caught.value is error


def _pooled():
    net = Network(("A", "B", "C"), (0, 1), (2, 2), (1, 1), (1, 1))
    units = UnitsSettings(1)
    mesh = ng.Mesh("m", 1, ng.CentralizedTE("optimized"), admission="none")
    return net, units, mesh


@pytest.mark.parametrize("entry", ["prepare", "run"])
@pytest.mark.parametrize("query_type", [CapacityQuery])
@pytest.mark.parametrize(
    ("destination", "offer"), [(3, 2**61), (2, 2**61), (3, 1), (2, 1)]
)
def test_resolvable_pools_check_the_graph_sum_before_binding_the_next_pair(
    entry,
    query_type,
    destination,
    offer,
):
    net, units, mesh = _pooled()
    query = query_type(
        (ng.Flow((0, 1), (2,)), ng.Flow((0,), (destination,))),
        mesh,
        offer=offer,
    )
    if entry == "prepare":

        def call():
            return ng_prepare(net, queries=(query,), units=units)

        root = ("queries", 0)
    else:
        prepared = ng_prepare(net, units=units)

        def call():
            return query.run(prepared)

        root = ("query",)
    if offer == 2**61:
        with pytest.raises(ng.UnitRangeError) as caught:
            call()
        assert caught.value.path == (*root, "offer")
        assert caught.value.units == 2**62 + 4
    elif destination == 3:
        with pytest.raises(ng.InputError) as caught:
            call()
        assert caught.value.path == (*root, "pairs", 1, "destinations", 0)
    else:
        assert call() is not None


def test_roster_pool_sum_precedes_an_invalid_sibling_leaf():
    net, units, mesh = _pooled()
    roster = (
        Demand("first", 2**61, ng.Flow((0, 1), (2,)), mesh),
        Demand("second", 1, ng.Flow((0,), (3,)), mesh),
    )
    with pytest.raises(ng.UnitRangeError) as caught:
        ng_prepare(net, units=units, demands={"d": roster})
    assert caught.value.path == ("demands", "d") and caught.value.units == 2**62 + 4


@pytest.mark.parametrize("kind", ["placement", "capacity"])
def test_python_fault_with_native_outcome_text_propagates_during_replay(
    kind, monkeypatch
):
    net = Network(("A", "B"), (0,), (1,), (1,), (1,))
    pair = ng.Flow((0,), (1,))
    forwarding = ng.ForwardingModel(ng.ShortestPaths())
    demand = Demand("d", 1, pair, forwarding)
    prepared = ng_prepare(net, demands={"d": (demand,)}, units=UnitsSettings(1))
    query = (
        PlacementQuery("d")
        if kind == "placement"
        else CapacityQuery((pair,), forwarding)
    )
    (installed,) = query.run(
        prepared, outputs=ng.Outputs(forwarding=True)
    ).outputs.forwarding
    error = ValueError(
        "lossy forwarding iteration did not reach a fixed point within the round limit"
    )

    def unexpected(*args, **kwargs):
        raise error

    if kind == "placement":
        monkeypatch.setattr(placement, "_replay_reactions", unexpected)
    else:
        from ngraph.analysis import capacity_replay

        monkeypatch.setattr(capacity_replay, "_replay_reactions", unexpected)
    with pytest.raises(ValueError) as caught:
        if kind == "placement":
            installed._run()
        else:
            _run_capacity(
                prepared, query, (ng.Case(),), ng.Outputs(), 1, deliveries=(ng.Case(),)
            )
    assert caught.value is error
