"""Public amount boundaries and their exact path-bearing refusals."""

from concurrent.futures import ProcessPoolExecutor
from fractions import Fraction
from multiprocessing import get_context
from pickle import dumps, loads

import numpy as np
import pytest

import ngraph as t3api
from ngraph import Case, Flow, InputError, InputTypeError, UnitRangeError
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from ngraph.utils.values import frozen_json
from tests.forwarding_inputs import OPTIMIZED
from tests.prepared import physical_statistics, prepare

LIMIT = 2**62
PAIR = Flow((0,), (1,))
FLOW = Flow((0,), (1,))


def line(amount=16, cost=1):
    return Network(("s", "t"), (0,), (1,), (amount,), (cost,))


def placed(amount, alpha):
    prepared = prepare(
        line(),
        demands={
            "d": (
                Demand(
                    "d",
                    amount,
                    FLOW,
                    forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
                ),
            )
        },
        units=UnitsSettings(1),
    )
    from ngraph import Outputs
    from tests.placement_fixture import placement_readings

    result = PlacementQuery("d", scale=alpha).run(
        prepared, workers=1, outputs=Outputs(drops_by_edge=True)
    )
    return placement_readings(prepared, "d", result).rows[0]


@pytest.mark.parametrize(
    "amount,alpha,expected",
    [
        (10.0, 0.3, 3),  # 10 times binary64 .3 is just below 3.
        (10.0, Fraction(3, 10), 3),
        (np.float32(0.3), 10, 4),  # float32 .3 is above 3/10.
    ],
)
def test_scale_rounds_up_once(amount, alpha, expected):
    row = placed(amount, alpha)
    assert row.reference_request_units == row.result.delivered == expected


def test_numpy_capacity_and_amount_preserve_the_scalar_value():
    single = np.float32(0.3)
    assert Demand(
        "d", single, FLOW, forwarding=t3api.ForwardingModel(t3api.ShortestPaths())
    ).rate == Fraction(5033165, 2**24)
    assert (
        Demand(
            "d",
            np.int64(2**53 + 1),
            FLOW,
            forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
        ).rate
        == 2**53 + 1
    )
    assert (
        type(
            Demand(
                "d",
                np.int64(2**53 + 1),
                FLOW,
                forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
            ).rate
        )
        is int
    )

    p = np.finfo(np.longdouble).nmant + 1
    half = np.longdouble("0.5")
    whole = np.longdouble(1)
    below = np.nextafter(whole, np.longdouble(0))
    expected = 1 - Fraction(1, 2**p)
    assert (
        Demand(
            "d", below, FLOW, forwarding=t3api.ForwardingModel(t3api.ShortestPaths())
        ).rate
        == expected
    )
    for supplied in ([below, whole], np.array([below, whole, whole])[::2]):
        physical = Network(("s", "t"), [0, 0], [1, 1], supplied, [1, 1])
        assert [
            Fraction(*value.as_integer_ratio())
            for value in physical.link_capacity[:, 0]
        ] == [expected, Fraction(1)]
        with pytest.raises(InputError, match="below one unit"):
            prepare(physical, units=UnitsSettings(1, precision=half))
        prepared = prepare(
            physical, units=UnitsSettings(Fraction(1, 2), precision=half)
        )
        assert prepared._topology.graph.edge_capacity_units().tolist() == [1, 2, 1, 2]
        report = prepared.units_report
        assert report.input_bound is not None
        assert report.input_bound.amount == expected
        assert report.input_bound.q_upper_bound == expected / 2
        assert report.split_bound is not None
        assert report.split_bound.capacity == expected
        assert report.split_bound.q_upper_bound == expected / 7
        assert report.achieved_precision == Fraction(7, 4) / expected
        auto = prepare(physical, units=UnitsSettings(precision=half))
        assert auto.q == Fraction(1, 8)
        assert auto.units_report.limited_by == "split_count"
        stats = physical_statistics(physical)
        assert stats.min_capacity == expected
        assert stats.max_capacity == 1
        assert stats.median_capacity == (expected + 1) / 2


@pytest.mark.parametrize("bad", [True, np.bool_(True)])
def test_booleans_are_not_amounts(bad):
    with pytest.raises(InputTypeError) as err:
        Demand("d", bad, FLOW, forwarding=t3api.ForwardingModel(t3api.ShortestPaths()))
    assert err.value.path == ("rate",) and err.value.value is bad
    assert (
        Demand(
            "d", 0, FLOW, forwarding=t3api.ForwardingModel(t3api.ShortestPaths())
        ).rate
        == 0
    )


def test_resolution_and_precision_are_checked_exactly_in_signature_order():
    with pytest.raises(InputError) as err:
        UnitsSettings(resolution=3, precision=0)
    assert type(err.value) is InputError
    assert err.value.path == ("resolution",) and err.value.value == 3

    near = Fraction(1, 2**60)
    with pytest.raises(InputError) as err:
        UnitsSettings(resolution=1 + near)
    assert err.value.path == ("resolution",) and err.value.value == 1 + near
    with pytest.raises(InputError) as err:
        UnitsSettings(resolution=1, precision=Fraction(1, 2) + near)
    assert err.value.path == ("precision",)
    assert UnitsSettings(resolution=1, precision=Fraction(1, 2)).precision == Fraction(
        1, 2
    )

    # The demand bound precision * 1 is just below 1/8; the link bound is looser.
    demands = {
        "d": (
            Demand(
                "d", 1, FLOW, forwarding=t3api.ForwardingModel(t3api.ShortestPaths())
            ),
        )
    }
    settings = UnitsSettings(precision=Fraction(1, 8) - near)
    report = prepare(line(), demands=demands, units=settings).units_report
    assert report.q == 0.0625 and report.precision == Fraction(1, 8) - near
    assert (
        prepare(
            line(), demands=demands, units=UnitsSettings(precision=0.125)
        ).units_report.q
        == 0.125
    )


def range_offer():
    prepared = prepare(line(), units=UnitsSettings(1))
    CapacityQuery((PAIR,), OPTIMIZED, offer=LIMIT).run(prepared)


def test_units_range_context_and_retry():
    units = UnitsSettings(1)
    prepared = prepare(line(), units=units)
    almost = Fraction(2 * LIMIT - 1, 2)
    for field in ("offer", "design_demand"):
        forwarding = t3api.Mesh("design", 1, t3api.CentralizedTE("optimized"))
        bad = CapacityQuery((PAIR,), forwarding, **{field: almost})
        with pytest.raises(UnitRangeError) as run:
            bad.run(prepared)
        with pytest.raises(UnitRangeError) as plan:
            prepare(line(), units=units, queries=(bad,))
        for error, path in [
            (run.value, ("query", field)),
            (plan.value, ("queries", 0, field)),
        ]:
            assert error.path == path and error.value == almost
            assert error.q == Fraction(1) and error.units == LIMIT
            assert "2^62" in error.reason
    demands = {
        "d": (
            Demand(
                "d", 1, FLOW, forwarding=t3api.ForwardingModel(t3api.ShortestPaths())
            ),
        )
    }
    scaled = prepare(line(), units=units, demands=demands)
    with pytest.raises(UnitRangeError) as run:
        PlacementQuery("d", scale=almost).run(scaled)
    assert (run.value.path, run.value.value, run.value.units) == (
        ("query", "scale"),
        almost,
        LIMIT,
    )
    assert placed(1, 1).reference_request_units == 1
    good = CapacityQuery((PAIR,), OPTIMIZED, offer=1).run(prepared)
    assert good.delivered[0, 0] == 1


def test_prepared_graph_capacity_and_cost_sums_have_distinct_refusals():
    units = UnitsSettings(1)
    with pytest.raises(UnitRangeError) as err:
        prepare(line(LIMIT // 2), units=units)
    assert (err.value.path, err.value.q, err.value.units) == (
        ("network", "link_capacity"),
        Fraction(1),
        LIMIT,
    )
    assert (
        prepare(line(LIMIT // 2 - 1), units=units)
        ._topology.graph.edge_capacity_units()
        .sum()
        == LIMIT - 2
    )
    with pytest.raises(InputError) as err:
        prepare(line(1, LIMIT // 2), units=units)
    assert type(err.value) is InputError
    assert (err.value.path, err.value.value) == (("network", "link_metric"), LIMIT)
    assert (
        prepare(line(1, LIMIT // 2 - 1), units=units)._topology.graph.edge_costs().sum()
        == LIMIT - 2
    )


def test_nested_json_preserves_key_as_one_path_segment():
    control = {"a.b": [0, 1]}
    assert frozen_json(control) == control
    with pytest.raises(InputTypeError) as err:
        frozen_json({"a.b": [0, (1,)]})
    assert err.value.path == ("attrs", "a.b", 1)
    assert err.value.value == (1,)


@pytest.mark.parametrize(
    "step,kind,path,value",
    [
        (lambda: UnitsSettings(3), InputError, ("resolution",), 3),
        (lambda: line(True), InputTypeError, ("link_capacity", 0), True),
        (range_offer, UnitRangeError, ("query", "offer"), LIMIT),
    ],
)
def test_public_input_errors_pickle(step, kind, path, value):
    with pytest.raises(kind) as err:
        step()
    error = loads(dumps(err.value))
    assert type(err.value) is type(error) is kind
    assert isinstance(error, TypeError) == (kind is InputTypeError)
    assert (error.path, error.value, error.reason, str(error)) == (
        path,
        value,
        err.value.reason,
        str(err.value),
    )
    if kind is UnitRangeError:
        assert error.q == Fraction(1) and error.units == LIMIT


def test_range_error_crosses_a_spawned_worker():
    with ProcessPoolExecutor(
        max_workers=1, mp_context=get_context("spawn")
    ) as executor:
        with pytest.raises(UnitRangeError) as err:
            executor.submit(range_offer).result(timeout=20)
    assert type(err.value) is UnitRangeError
    assert (err.value.path, err.value.value, err.value.q, err.value.units) == (
        ("query", "offer"),
        LIMIT,
        Fraction(1),
        LIMIT,
    )
    assert str(err.value) == f"query.offer: {err.value.reason}, got {LIMIT}"


def test_amount_range_names_first_bad_column_position_across_numeric_lanes():
    values = [1] * 11
    # Position 2 takes the exact lane, 10 the native one. A string sort would report 10 first.
    values[2] = Fraction(4 * LIMIT + 1, 4)
    values[10] = float(LIMIT)
    network = Network(("s", "t"), [0] * 11, [1] * 11, values, [1] * 11)
    with pytest.raises(UnitRangeError) as err:
        prepare(network, units=UnitsSettings(1))
    assert err.value.path == ("network", "link_capacity", 2)
    assert (err.value.value, err.value.q, err.value.units) == (
        values[2],
        Fraction(1),
        LIMIT,
    )
    control = Network(("s", "t"), [0] * 11, [1] * 11, [1] * 11, [1] * 11)
    assert (
        prepare(
            control, units=UnitsSettings(1)
        ).units_report.augmented_capacity_sum_units
        == 22
    )


def test_planned_pooled_scale_retains_the_original_query_position():
    network = Network(("s", "t", "spare"), (0,), (1,), (16,), (1,))
    demands = {
        "pooled": (
            Demand(
                "pooled",
                1,
                Flow((0, 2), (1,)),
                forwarding=t3api.Mesh(
                    "te-16", 16, t3api.CentralizedTE("optimized", prefer_headroom=True)
                ),
            ),
        ),
    }
    query = PlacementQuery("pooled", scale=LIMIT)
    with pytest.raises(UnitRangeError) as err:
        prepare(network, units=UnitsSettings(1), demands=demands, queries=(query,))
    assert (err.value.path, err.value.value, err.value.q, err.value.units) == (
        ("queries", 0, "scale"),
        LIMIT,
        Fraction(1),
        LIMIT,
    )
    good = PlacementQuery("pooled", scale=1)
    prepared = prepare(
        network, units=UnitsSettings(1), demands=demands, queries=(good,)
    )
    assert good.run(prepared).delivered[0, 0] == 1


def test_case_capacity_compares_exact_values_before_quantization():
    declared = Fraction(1, 10)
    prepared = prepare(line(declared), units=UnitsSettings(Fraction(1, 16)))
    amount = 0.1  # Binary64 0.1 lies above 1/10 even though both floor to one unit.
    query = CapacityQuery((PAIR,), OPTIMIZED)
    with pytest.raises(InputError) as err:
        query.run(prepared, cases=(Case(capacities={0: amount}),), workers=1)
    assert err.value.path == ("cases", 0, "capacities", 0)
    assert err.value.reason == "capacity exceeds the prepared link capacity"
    assert err.value.value is amount

    retry = CapacityQuery((PAIR,), OPTIMIZED)
    assert (
        retry.run(
            prepared, cases=(Case(capacities={0: declared}),), workers=1
        ).delivered[0, 0]
        == 1
    )


def test_capacity_offer_is_exact_at_the_half_unit():
    prepared = prepare(line(), units=UnitsSettings(2**-32))
    # Exactly half of q rounds up. Reading the printed decimal would round down.
    for offer in (2**-33, Fraction(1, 2**33)):
        query = CapacityQuery((PAIR,), OPTIMIZED, offer=offer)
        result = query.run(prepared, workers=1)
        assert result.requested.tolist() == result.delivered.tolist() == [[1]]


def test_directional_column_length_names_the_refused_input():
    raw = [[1, 1], [1, 1]]
    assert Network(("s", "t"), [0], [1], [1], [1]).link_capacity.tolist() == [[1, 1]]
    with pytest.raises(InputTypeError) as err:
        Network(("s", "t"), [0], [1], raw, [1])
    assert err.value.path == ("link_capacity",) and err.value.value is raw
    assert (
        str(err.value) == f"link_capacity: expected 1 values, one per link, got {raw!r}"
    )


def test_floor_range_keeps_the_first_legal_auto_quantum():
    # A trial of q=1/2 puts the sum beyond the domain. At q=1, each
    # direction is either side of the range boundary before rounding.
    capacity = Fraction(LIMIT, 2) - Fraction(1, 4)
    query = CapacityQuery((PAIR,), OPTIMIZED, offer=1)
    report = prepare(
        line(capacity), queries=(query,), units=UnitsSettings(precision=Fraction(1, 2))
    ).units_report
    assert (report.q, report.limited_by, report.augmented_capacity_sum_units) == (
        1,
        "range",
        LIMIT - 2,
    )
    assert report.range_limit.tested_q == Fraction(1, 2)


@pytest.mark.parametrize("lane", [float, Fraction])
def test_floor_available_directions_before_case_reductions(lane):
    # The scalar exact and binary64 lanes both convert each direction before
    # adding the whole units. A reduction in one direction keeps the opposite one.
    raw = (lane(Fraction(5, 2)), lane(Fraction(21, 2)))
    n = Network(("s", "t"), (0,), (1,), (raw,), (1,))
    p = prepare(n, units=UnitsSettings(1))
    result = CapacityQuery((PAIR, Flow((1,), (0,))), OPTIMIZED).run(
        p,
        cases=(Case(), Case(capacities={t3api.DirectedLink(0, 0): Fraction(7, 4)})),
        workers=1,
    )
    assert p.units_report.augmented_capacity_sum_units == 12
    assert result.delivered.tolist() == [[2, 10], [1, 10]]


def test_capacity_input_budget_is_one_quantum_but_split_bound_still_selects_q():
    report = prepare(
        line(10), units=UnitsSettings(precision=Fraction(1, 10))
    ).units_report
    # The input budget is p * 10 = 1. The split budget is tighter:
    # (2 nodes + 2 directions) / 4 + 2 = 3, so q <= 1/3 and q = 1/4.
    assert report.input_bound.q_upper_bound == 1
    assert report.split_bound.q_upper_bound == Fraction(1, 3)
    assert (report.q, report.limited_by, report.achieved_precision) == (
        Fraction(1, 4),
        "split_count",
        Fraction(3, 40),
    )


def test_long_binary_capacity_lane_matches_the_graph_total():
    network = Network(("s", "t"), (0,) * 9, (1,) * 9, (2.5,) * 9, (1,) * 9)
    prepared = prepare(network, units=UnitsSettings(1))
    assert prepared.units_report.augmented_capacity_sum_units == 36
    assert prepared._topology.graph.edge_capacity_units().tolist() == [2] * 18


def test_long_mixed_capacity_lane_refuses_only_at_the_sum_bound():
    def graph(total):
        # The eight symmetric directions contribute 8 * 2 * floor(2.5) = 32.
        # The ninth link adds a single exact wide capacity.
        capacities = (2.5,) * 8 + ((total - 32, 0),)
        return Network(("s", "t"), (0,) * 9, (1,) * 9, capacities, (1,) * 9)

    prepared = prepare(graph(LIMIT - 1), units=UnitsSettings(1))
    assert prepared.units_report.augmented_capacity_sum_units == LIMIT - 1
    with pytest.raises(UnitRangeError, match="augmented capacity sum") as refused:
        prepare(graph(LIMIT), units=UnitsSettings(1))
    assert (refused.value.path, refused.value.q, refused.value.units) == (
        ("network", "link_capacity"),
        1,
        LIMIT,
    )


@pytest.mark.parametrize(("lanes", "amount"), [(1, Fraction(9, 10)), (9, 0.9)])
def test_positive_subunit_link_capacity_refuses_the_direction(lanes, amount):
    values = [(1, 1)] * (lanes - 1) + [(1, amount)]
    n = Network(("s", "t"), (0,) * lanes, (1,) * lanes, values, (1,) * lanes)
    with pytest.raises(InputError, match="below one unit of the quantum 1") as refused:
        prepare(n, units=UnitsSettings(1))
    assert refused.value.path == ("network", "link_capacity", lanes - 1, 1)
    assert refused.value.value == amount

    auto = prepare(n)
    assert 0 < auto.q <= amount
    expected = Fraction(amount) // auto.q
    assert auto._topology._base_directional_units[-1, 1] == expected
