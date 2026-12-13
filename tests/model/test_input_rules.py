"""Input normalization and typed validation preserve scalar values and refusal details."""

from decimal import Decimal
from enum import Enum, IntEnum, StrEnum
from fractions import Fraction
from types import SimpleNamespace

import numpy as np
import pytest

from ngraph import (
    ControllerGroup,
    DirectedLink,
    Flow,
    ForwardingGroup,
    ForwardingModel,
    InputTypeError,
    Outputs,
    PinnedRoutes,
    RouteSpec,
    ShortestPaths,
    WCMPController,
)
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand, Split, Unplaced
from ngraph.utils.values import frozen_json, json_copy
from tests.prepared import physical_statistics

EDGE = DirectedLink(0, 0)


def physical_cost(value):
    return Network(("A", "B"), (0,), (1,), (1,), (value,)).link_metric.tolist()[0][0]


TEXT = [
    (
        lambda value: Demand(
            value, 1, Flow((0,), (1,)), ForwardingModel(ShortestPaths())
        ),
        "id",
        "id",
    ),
    (lambda value: RouteSpec(head=0, support=value), "support", "support"),
]
FLAGS = [
    (
        lambda value: Outputs(by_source=value),
        "by_source",
        "by_source",
    ),
    (
        lambda value: Outputs(cost_distribution=value),
        "cost_distribution",
        "cost_distribution",
    ),
]
INTEGERS = [
    (
        lambda value: SimpleNamespace(cost=physical_cost(value)),
        "cost",
        "link_metric[0]",
        1,
    ),
    (
        lambda value: RouteSpec(head=0, support="s", weight=value),
        "weight",
        "weight",
        0,
    ),
]
AMOUNTS = [
    (
        lambda value: SimpleNamespace(
            capacity=Network(
                ("A", "B"), (0,), (1,), (value,), (1,)
            ).link_capacity.tolist()[0][0]
        ),
        "capacity",
        "link_capacity[0]",
    ),
    (
        lambda value: Demand(
            "d", value, Flow((0,), (1,)), ForwardingModel(ShortestPaths())
        ),
        "rate",
        "rate",
    ),
]


def enum_text(kind, value):
    if kind == "strenum":
        return StrEnum("TextValue", {"VALUE": value}).VALUE
    return Enum("TextValue", {"VALUE": value}, type=str).VALUE


@pytest.mark.parametrize("kind", ["strenum", "mixin"])
@pytest.mark.parametrize(
    "build,field,literal",
    [
        (lambda v: WCMPController(scope=v), "scope", "next_hop"),
    ],
)
def test_text_enum_fields_store_their_plain_values(kind, build, field, literal):
    member = enum_text(kind, literal)
    stored = getattr(build(member), field)
    assert type(stored) is str
    assert stored == literal
    assert member.value == literal


@pytest.mark.parametrize("kind", ["strenum", "mixin"])
def test_text_enum_attributes_keys_bounds_and_exact_shares(kind):
    member = enum_text(kind, "spine")
    key = enum_text(kind, "role")
    attrs = frozen_json({key: member})
    assert attrs == {"role": "spine"}
    assert type(next(iter(attrs))) is str
    assert type(attrs["role"]) is str


@pytest.mark.parametrize("form", ["intenum", "int-mixin", "float-mixin"])
def test_numeric_enums_store_plain_integer_and_json_values(form):
    if form == "intenum":
        member = IntEnum("Number", {"VALUE": 2}).VALUE
    else:
        member = Enum(
            "Number", {"VALUE": 2}, type=int if form == "int-mixin" else float
        ).VALUE
    cost = physical_cost(member)
    assert type(cost) is int and cost == 2 == member.value
    scalar = frozen_json(member)
    assert type(scalar) is (float if form == "float-mixin" else int)
    assert scalar == 2 == member.value
    assert frozen_json({"value": member})["value"] == scalar


def test_a_fractional_float_enum_is_json_but_not_an_integer():
    member = Enum("Ratio", {"HALF": 2.5}, type=float).HALF
    stored = frozen_json(member)
    assert type(stored) is float and stored == 2.5
    with pytest.raises(ValueError, match="expected an integer"):
        physical_cost(member)
    assert physical_cost(2.0) == 2


@pytest.mark.parametrize("entry", ["frozen-json", "json-copy"])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    "duration",
    [np.timedelta64(2, "D"), np.timedelta64("NaT", "D"), np.timedelta64("NaT", "ns")],
)
def test_numpy_duration_conversion_failures_keep_the_json_label(
    entry, nested, duration
):
    def convert(value):
        data = {"elapsed": [value]} if nested else value
        return (frozen_json if entry == "frozen-json" else json_copy)(
            data, ("payload",)
        )

    label = "payload.elapsed[0]" if nested else "payload"
    with pytest.raises(InputTypeError) as error:
        convert(duration)
    assert (
        str(error.value)
        == f"{label}: expected finite JSON data (numpy.timedelta64), got {duration!r}"
    )
    assert error.value.path == (("payload", "elapsed", 0) if nested else ("payload",))
    assert error.value.value is duration
    assert error.value.__cause__ is None
    for valid in (np.int64(2), np.timedelta64(2, "ns")):
        stored = convert(valid)
        scalar = stored["elapsed"][0] if nested else stored
        assert type(scalar) is int and scalar == 2


@pytest.mark.parametrize(("build", "field", "label"), TEXT)
def test_a_text_field_is_a_nonempty_str_and_whitespace_is_part_of_a_name(
    build, field, label
):
    assert getattr(build(np.str_("A")), field) == "A"
    assert type(getattr(build(np.str_("A")), field)) is str
    assert getattr(build(" "), field) == " "  # a name, as preparation's rule had it
    for bad, shown in (
        (b"A", "b'A'"),
        (1, "1"),
        (True, "True"),
        (None, "None"),
        (np.int64(1), "np.int64(1)"),
    ):
        with pytest.raises(ValueError) as error:
            build(bad)
        expected = (
            "write exactly one of nodes, links or support"
            if bad is None and field == "support"
            else f"{label}: expected text, got {shown}"
        )
        assert str(error.value).startswith(expected)
    with pytest.raises(ValueError) as error:
        build("")
    assert str(error.value) == f"{label}: expected a nonempty name, got ''"


@pytest.mark.parametrize(("build", "field", "label"), FLAGS)
def test_a_flag_is_a_bool_or_a_numpy_bool(build, field, label):
    for given, stored in ((True, True), (np.False_, False)):
        value = getattr(build(given), field)
        assert value is stored
    for bad in ("false", 1, 0.0, np.int64(1)):
        with pytest.raises(ValueError) as error:
            build(bad)
        assert str(error.value) == f"{label}: expected bool, got {bad!r}"


@pytest.mark.parametrize(("build", "field", "label", "minimum"), INTEGERS)
def test_an_integer_is_an_int_a_numpy_integer_or_an_integral_float(
    build, field, label, minimum
):
    for given in (3, np.int64(3), 3.0, np.float32(3.0)):
        value = getattr(build(given), field)
        assert value == 3 and type(value) is int
    for bad in (True, np.True_, 2.5, np.float64(2.5), "3", Fraction(3), float("nan")):
        with pytest.raises(ValueError) as error:
            build(bad)
        assert str(error.value) == f"{label}: expected an integer, got {bad!r}"
    with pytest.raises(ValueError) as error:
        build(minimum - 1)
    assert str(error.value).startswith(f"{label}: integer outside [{minimum}, ")
    assert str(error.value).endswith(f"got {minimum - 1}")


@pytest.mark.parametrize(("build", "field", "label"), AMOUNTS)
def test_real_input_validation_preserves_exact_amounts(build, field, label):
    samples = (2, 2.5, np.float32(2.5), np.int64(2), Fraction(5, 2))
    expected = (
        (2, 2.5, 2.5, 2, Fraction(5, 2))
        if label in ("link_capacity[0]", "rate")
        else (2.0, 2.5, 2.5, 2.0, 2.5)
    )
    for given, known in zip(samples, expected, strict=True):
        value = getattr(build(given), field)
        assert value == known and type(value) is type(known)
    for bad in (True, np.True_, "1", None):
        with pytest.raises(ValueError) as error:
            build(bad)
        assert (
            str(error.value) == f"{label}: expected a finite real number, got {bad!r}"
        )
    for bad in (-1, float("nan"), float("inf")):
        with pytest.raises(ValueError) as error:
            build(bad)
        assert str(error.value) == (
            f"{label}: expected a finite nonnegative amount, got {bad!r}"
        )


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (lambda: PinnedRoutes(()), "routes: expected a nonempty ordered list"),
        (
            lambda: ForwardingModel(PinnedRoutes(("r",)), admission="lossy"),
            "admission: expected one of controlled, none, got 'lossy'",
        ),
        (
            lambda: PinnedRoutes(("r",), allocation="optimized"),
            "allocation: expected one of equal, weighted, got 'optimized'",
        ),
        (
            lambda: PinnedRoutes(("r",), edge_weights="w"),
            "edge_weights: write allocation='weighted'",
        ),
        (
            lambda: PinnedRoutes(
                ("r",),
                allocation="weighted",
                edge_weights="w",
                residual=((1, 0),),
            ),
            "residual: write edge_weights or residual",
        ),
        (
            lambda: RouteSpec(nodes=(0,)),
            "nodes: a node route needs at least two nodes, got (0,)",
        ),
        (
            lambda: RouteSpec(head=0, links=()),
            "links: a link route needs at least one link",
        ),
        (
            lambda: ControllerGroup(-1, EDGE),
            "share: expected a finite nonnegative amount, got -1",
        ),
        (
            lambda: ControllerGroup(1),
            "write exactly one of edge and children",
        ),
        (
            lambda: ControllerGroup(1, children=()),
            "write exactly one of edge and children",
        ),
        (
            lambda: ControllerGroup(share=-1, children=(ControllerGroup(1, EDGE),)),
            "share: expected a finite nonnegative amount, got -1",
        ),
        (
            lambda: ControllerGroup(children=()),
            "write exactly one of edge and children",
        ),
        (
            lambda: ForwardingGroup(0, ()),
            "groups: write one or more ControllerGroups",
        ),
    ],
)
def test_a_local_rule_refuses_where_the_object_is_built(build, message):
    with pytest.raises(ValueError) as error:
        build()
    assert str(error.value).startswith(message)


def test_route_head_accepts_an_index():
    for value in (1, np.int64(1)):
        spec = RouteSpec(head=value, support="s")
        assert spec.head == 1 and type(spec.head) is int
    for value in (np.str_("A"), " ", b"A", True, None, -1, ""):
        with pytest.raises(ValueError, match="head:"):
            RouteSpec(head=value, support="s")


def test_a_cost_is_below_2_to_the_62():
    assert physical_cost((1 << 62) - 1) == (1 << 62) - 1
    with pytest.raises(ValueError) as error:
        physical_cost(1 << 62)
    assert (
        str(error.value) == f"link_metric[0]: integer outside [1, 2^62), got {1 << 62}"
    )


def test_valid_controls_build():
    assert ForwardingModel(PinnedRoutes(("r",)), "none").routing.routes == ("r",)
    assert RouteSpec(nodes=(0, 1)).nodes == (0, 1)
    assert RouteSpec(links=(0,), head=0).links == (0,)
    assert ForwardingGroup(
        0, (ControllerGroup(share=0, children=(ControllerGroup(0, EDGE),)),)
    ).groups
    assert UnitsSettings(np.str_("auto")).resolution == "auto"
    assert type(UnitsSettings(np.str_("auto")).resolution) is str


def test_exported_costs_are_the_links_integers():
    from netlab_model import ask, build_model

    from tests.prepared import prepare_request as prepare

    physical = Network(("A", "B"), (0, 1), (1, 0), (1, 1), (3.0, 7))
    assert physical.link_metric.tolist() == [[3, 3], [7, 7]]
    assert all(type(cost) is int for cost in physical.link_metric[:, 0].tolist())
    stats = physical_statistics(physical)
    model = build_model(
        {
            "network": {
                "nodes": {"A": {}, "B": {}},
                "links": {
                    "ab": {"ends": ["A", "B"], "capacity": 1, "metric": 3.0},
                    "ba": {"ends": ["B", "A"], "capacity": 1, "metric": 7},
                },
            },
            "questions": {
                "flow": {"type": "max_flow", "source": "A", "destination": "B"}
            },
        }
    )
    prepared = prepare(ask(model, "flow"))
    costs = prepared.network.link_metric.ravel().tolist()
    assert sorted(costs) == [3, 3, 7, 7] and {type(cost) for cost in costs} == {int}
    assert len(costs) == 4 and stats.link_count == 2
    assert (stats.min_cost, stats.max_cost) == (3, 7)


@pytest.mark.parametrize(
    "make_collection",
    [
        set,
        frozenset,
        pytest.param(lambda values: dict.fromkeys(values).keys(), id="dict-keys"),
    ],
)
def test_ordered_demand_children_require_an_order(make_collection):
    import ngraph as ng

    flow = ng.Flow((0,), (1,))
    missing = Unplaced("absent")
    with pytest.raises(ng.InputTypeError) as found:
        Split(make_collection((flow, missing)))
    assert found.value.path == ("children",)
    assert (
        found.value.reason
        == "expected an ordered collection (received a set-like value)"
    )
    assert Split((flow, missing)).children == (flow, missing)
    assert Split((missing, flow)).children == (missing, flow)
    with pytest.raises(ng.InputTypeError) as found:
        ng.RouteSpec(nodes=make_collection((0, 1)))
    assert found.value.path == ("nodes",)
    assert ng.RouteSpec(nodes=(1, 0)).nodes == (1, 0)
    with pytest.raises(ng.InputTypeError) as found:
        Network(("A", "B"), (0, 0), (1, 1), make_collection((2, 6)), (1, 1))
    assert found.value.path == ("link_capacity",)
    assert Network(
        ("A", "B"), (0, 0), (1, 1), (6, 2), (1, 1)
    ).link_capacity.tolist() == [[6, 6], [2, 2]]


def test_distributed_cost_stretch_requires_an_exact_ratio():
    import ngraph as ng

    for value, expected in (
        (np.int64(1), Fraction(1)),
        (Fraction(6, 5), Fraction(6, 5)),
    ):
        assert ng.DistributedTE(max_stretch=value).max_stretch == expected
    for value in (1.2, np.float32(1.2), "1.2", True, Decimal("1.2")):
        with pytest.raises(ng.InputTypeError) as found:
            ng.DistributedTE(max_stretch=value)
        assert found.value.path == ("max_stretch",)
        assert found.value.reason == "expected an integer or Fraction"
    with pytest.raises(ng.InputError) as found:
        ng.DistributedTE(max_stretch=Fraction(5, 6))
    assert found.value.path == ("max_stretch",)
