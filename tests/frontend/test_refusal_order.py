"""Refusal boundaries for controller groups, native outcomes and pooled ranges."""

import netlab_model as nm
import pytest

import ngraph as ng
from ngraph import frontend
from ngraph.analysis import capacity, placement
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.frontend.test_published_readings import _model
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
    [(placement, "_entries", "fit"), (capacity, "_solve", "flow")],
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


def test_roster_pool_sum_precedes_an_invalid_sibling_leaf():
    net, units, mesh = _pooled()
    roster = (
        Demand("first", 2**61, ng.Flow((0, 1), (2,)), mesh),
        Demand("second", 1, ng.Flow((0,), (3,)), mesh),
    )
    with pytest.raises(ng.UnitRangeError) as caught:
        ng_prepare(net, units=units, demands={"d": roster})
    assert caught.value.path == ("demands", "d") and caught.value.units == 2**62 + 4
