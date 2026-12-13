"""Forwarding vocabulary belongs to the typed engine boundary."""

from enum import IntEnum

import netgraph_core as core
import numpy as np
import pytest

import ngraph as ng
from ngraph import Outputs
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from tests.prepared import prepare as ng_prepare


def test_termination_codes_are_owned_and_fit_signed_int8():
    expected = {
        "NOT_RUN": -1,
        "COMPLETE": 0,
        "NO_ROUTE": 1,
        "EXHAUSTED": 2,
        "NO_ACTIVE_WEIGHT": 3,
    }
    assert issubclass(ng.Termination, IntEnum)
    assert ng.Termination is not core.Termination
    assert {member.name: int(member) for member in ng.Termination} == expected
    assert {
        name: ng.Termination(int(value)).name
        for name, value in core.Termination.__members__.items()
    } == {name: name for name in expected if name != "NOT_RUN"}
    cells = np.array(list(ng.Termination), dtype=np.int8)
    assert cells.tolist() == [-1, 0, 1, 2, 3]
    assert [ng.Termination(value).name for value in cells] == list(expected)
    with pytest.raises(AttributeError):
        _ = ng.Termination.DONE


def test_no_standalone_alias_or_native_enum_is_exported():
    unavailable = {
        "Admission",
        "RouteAllocation",
        "SourceAllocation",
        "WeightBasis",
        "RouteTieBreak",
        "TunnelStatus",
        "TunnelCount",
        "AbsoluteCost",
        "CostStretch",
    }
    assert unavailable.isdisjoint(ng.__all__)
    for name in unavailable:
        with pytest.raises(AttributeError):
            getattr(ng, name)
    native = {
        id(value)
        for value in vars(core).values()
        if isinstance(value, type) and hasattr(value, "__members__")
    }
    assert native.isdisjoint(id(getattr(ng, name)) for name in ng.__all__)
    assert ng.ForwardingModel(ng.ShortestPaths(), admission="none").admission == "none"


@pytest.mark.parametrize(
    "admission,expected", [("controlled", [2, 2]), ("none", [2, 6])]
)
def test_amended_forwarding_names(admission, expected):
    network = Network(("s", "t"), (0, 0), (1, 1), (2, 10), (1, 1))
    prepared = ng_prepare(network, units=UnitsSettings(1))
    routing = ng.ShortestPaths(
        allocation="equal", source_allocation="equal", tie_break="fewer_hops"
    )
    model = ng.ForwardingModel(routing, admission=admission)
    query = CapacityQuery((ng.Flow((0,), (1,)),), model, offer=12)
    result = query.run(prepared, workers=1, outputs=Outputs(edge_flows=True))
    assert result.requested.tolist() == [[12]]
    assert result.delivered.tolist() == [[sum(expected)]]
    assert result.outputs.edge_flows.links[0, 0, :, 0].tolist() == expected
    assert type(model.admission) is str

    for value, kind in (
        ("lossy", ng.InputError),
        (core.Admission.LOSSY, ng.InputTypeError),
    ):
        with pytest.raises(kind) as err:
            ng.ForwardingModel(routing, admission=value)
        assert type(err.value) is kind
        assert err.value.path == ("admission",) and err.value.value is value


@pytest.mark.parametrize(
    "field,bad,kind",
    [
        ("allocation", "weighed", ng.InputError),
        ("source_allocation", core.SourceAllocation.EQUAL, ng.InputTypeError),
        ("tie_break", "higher_bandwidth", ng.InputError),
    ],
)
def test_shortest_paths_refuses_misspelled_or_native_enum_values(field, bad, kind):
    with pytest.raises(kind) as err:
        ng.ShortestPaths(**{field: bad})
    assert type(err.value) is kind and err.value.path == (field,)
    assert err.value.value is bad
    value = {
        "allocation": "equal",
        "source_allocation": "equal",
        "tie_break": "fewer_hops",
    }[field]
    assert getattr(ng.ShortestPaths(**{field: value}), field) == value
