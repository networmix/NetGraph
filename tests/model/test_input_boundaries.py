"""Typed inputs retain exact bounds, ordinary scalar values and refusal details."""

import json
from fractions import Fraction

import numpy as np
import pytest

from ngraph import (
    ControllerGroup,
    DirectedLink,
    Flow,
    ForwardingGroup,
    ForwardingModel,
    InputTypeError,
    PinnedRoutes,
    RouteSpec,
    ShortestPaths,
)
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network, RoutingDomain
from ngraph.utils.values import frozen_json, json_copy
from tests.forwarding_inputs import OPTIMIZED
from tests.prepared import prepare

PAIR = (Flow((0,), (1,)),)
COLLECTIONS = [
    (lambda value: ForwardingModel(ShortestPaths(), weights={"w": value}), "weights.w"),
    (
        lambda value: ForwardingModel(ShortestPaths(), supports={"s": value}),
        "supports.s",
    ),
    (lambda value: RouteSpec(nodes=value), "route.nodes"),
    (lambda value: RouteSpec(links=value, head=0), "route.links"),
    (lambda value: PinnedRoutes(value), "pinned.routes"),
    (lambda value: ControllerGroup(children=value), "children"),
    (lambda value: ForwardingGroup(0, value), "forwarding_group.groups"),
]


@pytest.mark.parametrize(
    "value,expected",
    [
        (np.bool_(True), True),
        (np.int64(-2), -2),
        (np.uint64(2**63), 2**63),
        (np.float32(1.5), 1.5),
        (np.float64(2.5), 2.5),
        (np.str_("x"), "x"),
    ],
)
def test_json_numpy_scalars_are_builtin_on_all_paths(value, expected):
    stored = frozen_json({"nested": [value]})
    assert stored["nested"][0] == expected
    assert type(stored["nested"][0]) is type(expected)
    assert json.loads(json.dumps(stored)) == {"nested": [expected]}
    stored = json_copy({np.str_("x"): [value]})
    assert type(next(iter(stored))) is str
    assert stored["x"][0] == expected and type(stored["x"][0]) is type(expected)


@pytest.mark.parametrize(
    "value", [np.float32("nan"), np.float32("inf"), np.float64("-inf")]
)
def test_json_numpy_nonfinite_is_refused(value):
    for build in (frozen_json, json_copy):
        with pytest.raises(ValueError, match="expected finite JSON data"):
            build(value)


@pytest.mark.parametrize("build,label", COLLECTIONS)
@pytest.mark.parametrize("value", [1, None])
def test_collection_type_refusals_name_the_field_and_raw_value(build, label, value):
    if value is None and label in ("route.nodes", "route.links"):
        with pytest.raises(ValueError) as error:
            build(value)
        assert error.value.reason == "write exactly one of nodes, links or support"
        return
    with pytest.raises(TypeError) as error:
        build(value)
    lookup = tuple(label.split("."))
    path = lookup if lookup[0] in ("supports", "weights") else lookup[-1:]
    field = ".".join(path)
    assert isinstance(error.value, InputTypeError)
    assert error.value.path == path
    assert error.value.value is value
    assert str(error.value) == f"{field}: expected a collection, got {value!r}"


def test_support_nonempty_children_iterators_and_exact_integral_shares():
    edge = DirectedLink(0, 0)
    model = ForwardingModel(ShortestPaths(), supports={"s": [edge]})
    assert model.supports["s"] == (edge,)
    for share in (2, 2.0, np.float32(2), np.int64(2)):
        child = ControllerGroup(share, edge)
        assert child.share == Fraction(2) and type(child.share) is Fraction
        assert ControllerGroup(share=share, children=(c for c in [child])).children == (
            child,
        )
    assert ControllerGroup(1.5, edge).share == Fraction(3, 2)
    with pytest.raises(InputTypeError):
        ControllerGroup(True, edge)


def test_range_refusals_include_raw_values():
    with pytest.raises(ValueError) as error:
        UnitsSettings(3)
    assert (
        str(error.value)
        == "resolution: expected a power of two from 2^-32 through 2^32, got 3"
    )
    with pytest.raises(TypeError, match="network: expected Network"):
        prepare(1)


def test_validated_inputs_are_not_checked_again_in_consumers(monkeypatch):
    import importlib

    module = importlib.import_module("ngraph.analysis.capacity")
    original = module.physical_amount
    calls = []

    def counted(value, label, **kwargs):
        calls.append(label)
        return original(value, label, **kwargs)

    monkeypatch.setattr(module, "physical_amount", counted)
    module.CapacityQuery(
        PAIR,
        ForwardingModel(ShortestPaths()),
        offer=2,
        design_demand=3,
    )
    assert calls == [("offer",), ("design_demand",)]
    workers = importlib.import_module("ngraph.analysis.workers")

    def unexpected(*args, **kwargs):
        raise AssertionError("a validated field was checked again")

    monkeypatch.setattr(workers, "integer", unexpected)
    assert workers.resolve_workers(2) == 2
    assert workers.resolve_workers("auto") >= 1
    topology = importlib.import_module("ngraph.analysis.topology")
    monkeypatch.setattr(topology, "physical_amount", unexpected, raising=False)
    network = Network(("s", "t"), (0,), (1,), (1,), (1,))
    with pytest.raises(AttributeError, match="has no attribute"):
        topology.compile_topology(network, 1)


@pytest.mark.parametrize(
    "build,message",
    [
        (
            lambda: ForwardingModel(ShortestPaths(), supports={"s": [1]}),
            "supports.s[0]: expected DirectedLink, got 1",
        ),
        (
            lambda: ForwardingModel(ShortestPaths(), weights={"w": [1]}),
            "weights.w[0]: expected a collection, got 1",
        ),
        (
            lambda: RouteSpec(head=0, links=["ab"]),
            "links[0]: expected an integer, got 'ab'",
        ),
        (
            lambda: ControllerGroup(children=[1]),
            "children[0]: expected ControllerGroup, got 1",
        ),
        (
            lambda: ForwardingGroup(0, [1]),
            "groups: write one or more ControllerGroups, got (1,)",
        ),
    ],
)
def test_record_collection_member_refusals_keep_the_value(build, message):
    with pytest.raises((TypeError, ValueError)) as error:
        build()
    assert str(error.value) == message


def test_object_type_refusals_keep_the_raw_value():
    with pytest.raises(TypeError) as error:
        MaxScaleQuery(1)
    assert str(error.value) == "demands: expected text, got 1"

    with pytest.raises(TypeError) as error:
        CapacityQuery(PAIR, forwarding=1)
    assert (
        str(error.value) == "query.forwarding: write a ForwardingModel or a Mesh, got 1"
    )


@pytest.mark.parametrize(
    "kind,field,expected",
    [
        ("capacity", "outputs", "expected Outputs"),
        ("placement", "demands", "text"),
        ("placement", "outputs", "Outputs"),
    ],
)
def test_object_field_type_refusals_keep_the_raw_value(kind, field, expected):
    demands = "empty"
    factories = {
        "capacity": lambda **kw: CapacityQuery(PAIR, OPTIMIZED).run(
            prepare(Network(("a", "b"), (), (), (), ())), **kw
        ),
        "placement": lambda **kw: PlacementQuery(**({"demands": demands} | kw))
        if "outputs" not in kw
        else PlacementQuery(demands).run(
            prepare(Network((), (), (), (), ()), demands={demands: ()}), **kw
        ),
    }
    with pytest.raises(TypeError) as error:
        factories[kind](**{field: 1})
    if isinstance(error.value, InputTypeError):
        assert error.value.path == (field,)
        assert error.value.value == 1
        assert (
            str(error.value)
            == f"{field}: {expected if kind == 'capacity' else 'expected ' + expected}, got 1"
        )
    else:
        expected_value = ", got 1"
        assert (
            str(error.value) == f"{kind}.{field}: expected {expected}{expected_value}"
        )


@pytest.mark.parametrize(
    "build,message",
    [
        (
            lambda: ForwardingModel(ShortestPaths(), weights={"w": [(1, 1)]}),
            "weights.w[0][0]: expected DirectedLink, got 1",
        ),
        (lambda: ControllerGroup(edge=1), "edge: expected DirectedLink, got 1"),
        (
            lambda: RoutingDomain(1),
            "nodes: expected a collection, got 1",
        ),
        (lambda: CapacityQuery(1, OPTIMIZED), "pairs: expected a collection, got 1"),
    ],
)
def test_record_field_type_refusals_keep_the_raw_value(build, message):
    with pytest.raises((TypeError, ValueError)) as error:
        build()
    assert str(error.value) == message
