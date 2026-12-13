"""Static input/count bounds, final validation and fixed prepared reports."""

from fractions import Fraction as F
from itertools import permutations, product

import netgraph_core as core
import pytest

import ngraph as t3api
from ngraph import (
    Flow,
    ForwardingModel,
    InputError,
    InputTypeError,
    ShortestPaths,
    UnitRangeError,
)
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.preparation import _prepare_columns
from ngraph.analysis.topology import _ColumnInput
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand, Split, Unplaced
from tests.controller.helpers import controller_inputs
from tests.controller.helpers import demand as controller_demand
from tests.forwarding_inputs import OPTIMIZED, declared
from tests.placement_fixture import network_of, placement_readings
from tests.prepared import prepare, prepare_network, run_scale

PAIR = (Flow((0,), (1,)),)
TE16 = t3api.Mesh("te-16", 16, t3api.CentralizedTE("optimized", prefer_headroom=True))
ECMP = t3api.ForwardingModel(t3api.ShortestPaths())


def line(capacity=1):
    return Network(("s", "t"), (0,), (1,), (capacity,), (1,))


def load(*policies, volume=1, name="d"):
    return tuple(
        Demand(f"{name}|{i}", volume, Flow((0,), (1,)), forwarding=declared(policy))
        for i, policy in enumerate(policies)
    )


def bound(*policies, capacity=1, volume=1, precision=0.25, resolution="auto"):
    return prepare(
        line(capacity),
        demands={"d": load(*policies, volume=volume)},
        units=UnitsSettings(resolution, precision),
    )


@pytest.mark.parametrize("library", [False, True])
def test_controlled_placement_includes_roster_in_its_unit_bound(library):
    demands = {"d": load(ECMP, ECMP)}
    query = PlacementQuery("d")
    net = line()
    settings = UnitsSettings(precision=0.25)
    if library:
        p = prepare(net, demands=demands, queries=(query,), units=settings)
    else:
        columns = _ColumnInput(net)
        p = _prepare_columns(columns, settings, demands, (query,), question="place")
    assert p._topology.q == 1 / 32
    assert p.units_report.split_bound.count == F(6)
    assert p.units_report.split_bound.group == ("demands", "d")
    assert p.units_report.split_bound.demands == 2


def test_two_planned_scales_count_the_roster_once():
    queries = tuple(PlacementQuery("d", scale=scale) for scale in (1, 2))
    p = prepare(
        line(),
        queries=queries,
        demands={"d": load(ECMP, ECMP)},
        units=UnitsSettings(precision=0.25),
    )
    assert p._topology.q == 1 / 32
    assert (
        p.units_report.split_bound.group,
        p.units_report.split_bound.demands,
        p.units_report.split_bound.count,
    ) == (("demands", "d"), 2, F(6))


@pytest.mark.parametrize(
    "policy",
    [
        t3api.ForwardingModel(t3api.ShortestPaths()),
        ForwardingModel(ShortestPaths()),
        core.FlowPolicyConfig(routing=core.ShortestPaths()),
    ],
)
def test_equal_lossless_declarations_count_expanded_leaves(policy):
    p = bound(policy, policy)
    assert p._topology.q == 1 / 32
    assert p.units_report.split_bound.demands == 2
    assert p.units_report.split_bound.count == F(6)


@pytest.mark.parametrize(
    "policy",
    [
        t3api.ForwardingModel(t3api.ShortestPaths(), admission="none"),
        t3api.ForwardingModel(t3api.ShortestPaths(allocation="weighted")),
        t3api.ForwardingModel(t3api.ShortestPaths(allocation="optimized")),
        t3api.ForwardingModel(t3api.CentralizedTE("optimized")),
        core.FlowPolicyConfig(
            routing=core.ShortestPaths(allocation=core.RouteAllocation.WEIGHTED)
        ),
    ],
)
def test_out_of_scope_models_add_no_equal_split_leaves(policy):
    p = bound(policy, policy)
    r = p.units_report
    assert p._topology.q == 1 / 16
    assert (
        r.split_bound.group,
        r.split_bound.demands,
        r.split_bound.tunnels,
        r.split_bound.count,
    ) == (None, 0, 0, F(3))


@pytest.mark.parametrize(
    "resolution,limited,q,target",
    [("auto", "input", 2**-10, True), (1, "declared", 1, False)],
)
def test_input_bound_uses_original_binary64_and_manual_reports_both(
    resolution, limited, q, target
):
    p = bound(
        t3api.ForwardingModel(t3api.ShortestPaths()),
        capacity=100,
        volume=1.0156,
        precision=0.001,
        resolution=resolution,
    )
    r = p.units_report
    assert (
        r.q,
        (r.q.numerator.bit_length() - r.q.denominator.bit_length()),
        r.mode,
        r.precision,
        r.limited_by,
        r.target_met,
    ) == (
        q,
        -10 if resolution == "auto" else 0,
        "auto" if resolution == "auto" else "manual",
        0.001,
        limited,
        target,
    )
    assert (
        r.input_bound.kind,
        r.input_bound.path,
        r.input_bound.q_upper_bound,
        r.input_bound.met,
    ) == (
        "input",
        ("demands", "d", 0, "rate"),
        F(0.001) * F(1.0156),
        resolution == "auto",
    )
    assert r.achieved_precision == max(F(q) / F(1.0156), F(q) * 3 / 100)
    assert r.split_bound.q_upper_bound == F(0.001) * 100 / 3
    assert r.split_bound.met == (resolution == "auto")
    assert r.range_limit is None
    assert p.rosters["d"]._demands[0].nominal_units == (
        1040 if resolution == "auto" else 2
    )


def test_equal_bounds_name_input_and_floor_wins_group_tie():
    net = network_of((("s", "t", 1, 1), ("u", "v", 1, 1)))
    ds = load(t3api.ForwardingModel(t3api.ShortestPaths()), volume=1 / 4)
    p = prepare(
        net,
        demands={"d": ds},
        units=UnitsSettings(precision=0.5),
    )
    r = p.units_report
    assert r.q == 1 / 8 and r.limited_by == "input"
    assert r.input_bound.q_upper_bound == r.split_bound.q_upper_bound == F(1, 8)
    assert (r.split_bound.group, r.split_bound.demands, r.split_bound.tunnels) == (
        None,
        0,
        0,
    )
    assert r.achieved_precision == F(1, 2) and r.target_met
    assert r.input_bound.met is True and r.split_bound.met is True


def test_input_and_group_ties_keep_preparation_order():
    first = load(ECMP, ECMP, name="z")
    second = load(ECMP, ECMP, name="a")
    queries = (
        CapacityQuery(
            PAIR,
            declared(
                core.FlowPolicyConfig(routing=core.DistributedTE(core.TunnelCount(1)))
            ),
            offer=1,
            design_demand=1,
        ),
        PlacementQuery("z"),
    )
    p = prepare(line(), queries=queries, demands={"z": first, "a": second})
    r = p.units_report
    assert r.input_bound.path == ("queries", 0, "offer")
    assert r.split_bound.path == ("network", "link_capacity", 0)
    assert (r.split_bound.group, r.split_bound.count) == (("demands", "z"), F(6))
    assert r.scope.queries == (0, 1)
    assert r.scope.rosters == ("z", "a")


def test_range_coarsens_after_static_choice_and_records_next_finer_failure():
    net = network_of((("s", "t", 2**41, 1),) * 2)
    ds = load(t3api.ForwardingModel(t3api.ShortestPaths()), volume=0.001)
    p = prepare(net, demands={"d": ds})
    r = p.units_report
    assert (r.q, r.limited_by, r.target_met) == (2**-18, "range", False)
    assert (
        r.range_limit.kind,
        r.range_limit.path,
        r.range_limit.tested_q,
        r.range_limit.units_value,
        r.range_limit.exclusive_limit,
        r.range_limit.met,
    ) == (
        "capacity_sum",
        ("network", "link_capacity"),
        2**-19,
        2**62,
        2**62,
        False,
    )
    assert r.augmented_capacity_sum_units == 2**61
    assert r.achieved_precision == F(2**-18) / F(0.001)
    assert r.input_bound.met is False and r.split_bound.met is True
    assert p.rosters["d"]._demands[0].nominal_units == 263


def test_exact_bounds_and_directed_sum_match_the_declared_amounts():
    p = bound(
        t3api.ForwardingModel(t3api.ShortestPaths()),
        capacity=100,
        volume=1 - F(1, 2**60),
        precision=0.5,
    )
    r = p.units_report
    assert (r.q, r.limited_by) == (0.25, "input")
    assert r.input_bound.amount == 1 - F(1, 2**60)
    assert r.input_bound.q_upper_bound == r.input_bound.amount / 2

    p = prepare(line(2**61 - 1), units=UnitsSettings(1))
    assert p.units_report.augmented_capacity_sum_units == 2**62 - 2
    assert p._topology.graph.edge_capacity_units().tolist() == [2**61 - 1] * 2
    with pytest.raises(UnitRangeError) as failure:
        prepare(line(2**61), units=UnitsSettings(1))
    assert (
        failure.value.path == ("network", "link_capacity")
        and failure.value.units == 2**62
    )


def test_exact_offers_and_volume_are_exported_at_the_same_quantum():
    p = bound(
        t3api.ForwardingModel(t3api.ShortestPaths()),
        capacity=100,
        volume=F(29, 200),
        resolution=1,
    )
    placed = PlacementQuery("d", scale=F(100)).run(p, workers=1)
    assert placed.accounting[0].declared == 15
    assert placed.scale == F(100)
    assert (placed.scale.numerator, placed.scale.denominator) == (100, 1)
    assert p.rosters["d"]._expansion_template[0].physical_volume == F(29, 200)
    result = CapacityQuery(PAIR, OPTIMIZED, offer=F(29, 2)).run(p, workers=1)
    assert result.delivered[0, 0] == 15
    assert result.requested.tolist() == [[15]]


@pytest.mark.parametrize(
    "volume,alpha",
    [(0.1, 10.0), (1, 1 + F(1, 2**60))],
)
def test_placement_does_not_lose_a_sub_float_remainder(volume, alpha):
    p = bound(
        t3api.ForwardingModel(t3api.ShortestPaths()),
        capacity=10,
        volume=volume,
        resolution=1,
    )
    placed = PlacementQuery("d", scale=alpha).run(p, workers=1)
    assert placed.scale == alpha
    assert placed.accounting[0].declared == 2
    assert placed.delivered[0, 0] == 2


def test_resolution_floor_reports_unmet_input_bound():
    p = bound(
        t3api.ForwardingModel(t3api.ShortestPaths()), volume=2**-40, precision=0.5
    )
    r = p.units_report
    assert (r.q, r.limited_by, r.achieved_precision, r.target_met) == (
        2**-32,
        "resolution_floor",
        F(256),
        False,
    )
    assert not r.input_bound.met and r.split_bound.met
    assert p.rosters["d"]._demands[0].nominal_units == 1


@pytest.mark.parametrize("net", [network_of(()), line(0)])
def test_no_positive_denominators_are_unbounded(net):
    r = prepare(net).units_report
    assert (
        r.q,
        (r.q.numerator.bit_length() - r.q.denominator.bit_length()),
        r.mode,
        r.limited_by,
        r.target_met,
    ) == (
        2**32,
        32,
        "auto",
        "unbounded",
        True,
    )
    assert (
        r.input_bound is r.split_bound is r.range_limit is r.achieved_precision is None
    )
    assert r.augmented_capacity_sum_units == 0 and r.weight_approximations == ()


def test_disabled_capacity_still_sets_the_bound_and_count():
    net = Network(("s", "t"), (0, 0), (1, 1), (100, 1), (1, 1))
    r = prepare_network(net, "auto", excluded_links=(1,)).units_report
    assert (
        r.q,
        r.split_bound.capacity,
        r.split_bound.nodes,
        r.split_bound.directed_links,
        r.split_bound.count,
    ) == (2**-12, 1.0, 2, 4, F(7, 2))
    assert r.split_bound.path == ("network", "link_capacity", 1)


@pytest.mark.parametrize("q", [2**-32, 2**32])
def test_manual_endpoints_keep_declared_reason(q):
    r = prepare(network_of(()), units=UnitsSettings(q)).units_report
    assert r.q == q and r.limited_by == "declared" and r.mode == "manual"
    assert r.target_met and r.achieved_precision is None


def test_manual_and_exhausted_range_refusals_have_legal_controls():
    with pytest.raises(UnitRangeError) as failure:
        prepare(line(2**61), units=UnitsSettings(1))
    assert (failure.value.path, failure.value.q, failure.value.units) == (
        ("network", "link_capacity"),
        F(1),
        2**62,
    )
    assert (
        prepare(
            line(2**61), units=UnitsSettings(2)
        ).units_report.augmented_capacity_sum_units
        == 2**61
    )
    with pytest.raises(UnitRangeError) as failure:
        prepare(line(2**95))
    assert (failure.value.path, failure.value.q, failure.value.units) == (
        ("network", "link_capacity", 0),
        F(2**32),
        2**63,
    )
    assert prepare(line())._topology.q == 2**-12


@pytest.mark.parametrize(
    "value", [True, False, 0, -1, 0.50001, float("inf"), float("nan"), "0.1"]
)
def test_precision_refusal_is_complete_and_has_endpoint_control(value):
    bad_type = type(value) in (bool, str)
    kind = InputTypeError if bad_type else InputError
    with pytest.raises(kind) as error:
        UnitsSettings(precision=value)
    assert type(error.value) is kind and error.value.path == ("precision",)
    assert error.value.value is value
    reason = (
        "expected a finite real number"
        if bad_type
        else "expected a number at most 0.5"
        if value == 0.50001
        else "expected a finite positive amount"
    )
    assert str(error.value) == f"precision: {reason}, got {value!r}"
    assert UnitsSettings(precision=0.5).precision == 0.5


def test_one_final_compile_and_masked_capacity_validation(monkeypatch):
    import importlib

    import ngraph.analysis.preparation as module

    evaluator = importlib.import_module("ngraph.analysis.capacity")
    compiled = []
    evaluated = []
    original_compile = module._compile_columns
    original_evaluate = evaluator.evaluate

    def compile(*args, **kwargs):
        compiled.append(args[1])
        return original_compile(*args, **kwargs)

    def evaluate(topology, query, pairs, options, workers, **kwargs):
        evaluated.append(
            (tuple(pairs), options.eligibility.node_allowed().tolist(), workers)
        )
        return original_evaluate(topology, query, pairs, options, workers, **kwargs)

    monkeypatch.setattr(module, "_compile_columns", compile)
    monkeypatch.setattr(evaluator, "evaluate", evaluate)
    step = CapacityQuery(PAIR, t3api.ForwardingModel(t3api.ShortestPaths()))
    p = prepare(line(100), queries=(step,))
    assert compiled == [p._topology.q] and len(evaluated) == 1
    assert evaluated[0][1:] == ([False, False], 1)
    assert step.run(p, workers=1).delivered[0, 0] * p._topology.q == 100


def test_capacity_validation_retains_direction_refusal_and_control():
    def question(link):
        model = t3api.ForwardingModel(
            t3api.ShortestPaths(allocation="weighted", edge_weights="w"),
            weights={"w": ((t3api.DirectedLink(link, 0), 1),)},
        )
        return CapacityQuery(PAIR, model)

    with pytest.raises(ValueError) as error:
        prepare(line(100), queries=(question(4),))
    assert error.value.path == (
        "queries",
        0,
        "forwarding",
        "weights",
        "w",
        0,
        0,
        "link",
    )
    assert error.value.reason == "unknown link"
    good = question(0)
    prepared = prepare(line(100), queries=(good,), units=UnitsSettings(1))
    assert good.run(prepared).delivered[0, 0] == 100


@pytest.mark.parametrize(
    "pooled,tunnels,count,q",
    [(False, 32, F(143, 4), 1 / 128), (True, 16, F(79, 4), 1 / 64)],
)
def test_capacity_tunnels_count_heads_from_the_selected_sources(
    pooled, tunnels, count, q
):
    routing = core.CentralizedTE(
        source_allocation=core.SourceAllocation.EQUAL, tunnel_count=core.TunnelCount(16)
    )
    policy = TE16 if pooled else core.FlowPolicyConfig(routing=routing)
    question = CapacityQuery((Flow((0, 1), (2,)),), declared(policy))
    p = prepare(two_sources(), queries=(question,), units=UnitsSettings(precision=0.5))
    b = p.units_report.split_bound
    assert (b.nodes, b.directed_links, b.group, b.demands, b.tunnels, b.count) == (
        3,
        4,
        ("queries", 0),
        0,
        tunnels,
        count,
    )
    assert p._topology.q == q


def test_later_small_offer_keeps_prepared_report():
    p = prepare(line(100))
    assert p._topology.q == 1 / 32
    r = CapacityQuery(PAIR, OPTIMIZED, offer=1 / 128).run(p, workers=1)
    assert r.delivered[0, 0] == 1
    assert r.q == p.units_report.q == F(1, 32)


def test_readme_and_square_mesh_hand_values():
    leaf = lambda site, i: f"site{site}/leaf/{i}"  # noqa: E731
    spine = lambda site, i: f"site{site}/spine/{i}"  # noqa: E731
    fabric = network_of(
        tuple(
            (leaf(site, i), spine(site, j), 100, 1)
            for site, i, j in product((1, 2), range(4), range(2))
        )
        + tuple((spine(1, j), spine(2, j), 50, 1) for j in range(2))
    )
    mesh = Network(
        ("N1", "N2", "N3", "N4"),
        (0, 0, 0, 1, 1, 2),
        (1, 2, 3, 2, 3, 3),
        (2, 1, 2, 2, 1, 2),
        (1, 1, 1, 1, 1, 1),
    )
    cases = (
        (
            fabric,
            Demand(
                "global",
                100,
                Flow(tuple(range(4)), tuple(range(6, 10))),
                forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
            ),
            -9,
            F(14),
            F(7, 12800),
            48,
        ),
        (
            mesh,
            Demand(
                "baseline",
                12,
                Split(tuple((Flow((a,), (b,)) for a, b in permutations(range(4), 2)))),
                forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
            ),
            -17,
            F(72),
            F(9, 16384),
            16,
        ),
    )
    for net, spec, exponent, count, achieved, L in cases:
        p = prepare(net, demands={"d": (spec,)})
        r = p.units_report
        assert (
            (r.q.numerator.bit_length() - r.q.denominator.bit_length()),
            r.limited_by,
            r.achieved_precision,
            r.target_met,
        ) == (
            exponent,
            "split_count",
            achieved,
            True,
        )
        assert r.split_bound.count == count
        assert r.split_bound.nodes + r.split_bound.directed_links == L
        assert p._topology.graph.num_nodes() + p._topology.graph.num_edges() == L
        assert (r.split_bound.count.numerator, r.split_bound.count.denominator) == (
            count.numerator,
            count.denominator,
        )


def test_fifty_source_merge_delivery_and_msd():
    names = [f"S{i:02d}" for i in range(50)]
    net = network_of(
        tuple(
            (source, spine, 1000, 1) for source in names for spine in ("X1", "X2", "X3")
        )
        + tuple((spine, "T", 1, 1) for spine in ("X1", "X2", "X3"))
    )
    spec = Demand(
        "d",
        100,
        Flow(tuple(range(50)), (50,)),
        forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
    )
    p = prepare(net, demands={"d": (spec,)})
    r = p.units_report
    assert (
        r.q,
        r.split_bound.nodes,
        r.split_bound.directed_links,
        r.split_bound.count,
        r.achieved_precision,
    ) == (2**-17, 54, 306, F(92), F(23, 32768))
    result = PlacementQuery("d").run(p, workers=1)
    delivered = int(result.delivered[0, 0])
    # 22 sources at 7864 and 28 at 7863 place exactly 131072 units on each
    # first spine; a 23rd larger share would overflow. This is one direct
    # lossless shared equal-DAG demand on positive original capacities.
    assert delivered == 50 * 7863 + 22 == 393172
    assert abs(F(delivered) * F(r.q) - 3) <= F(r.precision) * 3
    (scaled,) = run_scale(MaxScaleQuery("d"), p, resolution=F(1, 10000))
    assert scaled.scale == F(299, 10000)


@pytest.mark.parametrize(
    "q,expected,achieved", [("auto", 32769, F(7, 8192)), (1, 9, F(7, 2))]
)
def test_shared_route_delivery_and_declared_coarse_unit(q, expected, achieved):
    net = network_of(
        (
            ("A", "B", 100, 1),
            ("B", "D", 100, 2),
            ("A", "C", 100, 1),
            ("C", "X", 2, 1),
            ("C", "Y", 100, 1),
            ("X", "D", 100, 1),
            ("Y", "D", 100, 1),
        )
    )
    spec = Demand(
        "d",
        12,
        Flow((0,), (3,)),
        forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
    )
    p = prepare(net, demands={"d": (spec,)}, units=UnitsSettings(q))
    r = p.units_report
    assert (r.q, r.limited_by, r.achieved_precision, r.target_met) == (
        2**-12 if q == "auto" else 1,
        "split_count" if q == "auto" else "declared",
        achieved,
        q == "auto",
    )
    result = PlacementQuery("d").run(p, workers=1)
    assert result.delivered[0, 0] == expected
    if q == "auto":
        # I=32769 gives C floor(I/2)=16384 and X ceil(C/2)=8192, exactly
        # the rounded capacity. I+1 would give X 8193. All theorem premises hold.
        assert abs(F(expected) * F(r.q) - 8) <= F(r.precision) * 8


def test_tunnel_setup_is_a_discrete_observed_answer():
    net = network_of((("s", "t", 6, 1), ("s", "t", 4, 1)))
    config = core.FlowPolicyConfig(routing=core.DistributedTE(core.TunnelCount(2)))
    ds = load(config, volume=8 + 2**-12)
    p = prepare(net, demands={"d": ds})
    assert (p._topology.q, p.units_report.split_bound.count) == (2**-11, F(11, 2))
    result = PlacementQuery("d").run(p, workers=1)
    assert result.delivered[0, 0] == 16385
    # Exact setup asks each tunnel for 4+2^-13 and retains only the capacity-6
    # path. The whole-unit result is an observation, outside the delivery theorem.


def test_declared_heads_times_tunnels_avoid_zero_delivery_at_small_target():
    sources = [f"S{i:02d}" for i in range(12)]
    net = network_of(
        tuple((source, "H", 1000, 1) for source in sources) + (("H", "T", 10, 1),)
    )
    config = core.FlowPolicyConfig(
        routing=core.CentralizedTE(
            source_allocation=core.SourceAllocation.EQUAL,
            tunnel_count=core.TunnelCount(16),
        )
    )
    ds = (
        Demand(
            "d", 1000, Flow(tuple(range(1, 13)), (13,)), forwarding=declared(config)
        ),
    )
    p = prepare(net, demands={"d": ds}, units=UnitsSettings(precision=0.1))
    r = p.units_report
    assert (
        r.q,
        r.split_bound.nodes,
        r.split_bound.directed_links,
        r.split_bound.tunnels,
        r.split_bound.count,
    ) == (2**-8, 14, 26, 192, F(204))
    result = PlacementQuery("d").run(p, workers=1)
    assert result.delivered[0, 0] == 2560


def test_zero_capacity_member_does_not_reduce_delivery():
    net = network_of((("s", "t", 5, 1), ("s", "t", 0, 1)))
    ds = load(t3api.ForwardingModel(t3api.ShortestPaths()), volume=5)
    p = prepare(net, demands={"d": ds})
    assert p._topology.q == 2**-10 and p.units_report.target_met
    result = PlacementQuery("d").run(p, workers=1)
    assert result.delivered[0, 0] == 5120


def test_ordered_residual_is_an_observation_outside_single_demand_theorem():
    ds = tuple(
        Demand(
            f"d|{i}",
            amount,
            Flow((0,), (1,)),
            forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
            priority=i,
        )
        for i, amount in enumerate((9.9999, 10))
    )
    p = prepare(line(10), demands={"d": ds})
    assert p._topology.q == 2**-10 and p.units_report.split_bound.count == F(6)
    result = PlacementQuery("d").run(p, workers=1)
    assert result.delivered.tolist() == [[10240, 0]]


def test_uncapped_optimized_flow_is_exact_on_rounded_capacities():
    step = CapacityQuery(PAIR, OPTIMIZED)
    p = prepare(line(1.00015), queries=(step,))
    assert p._topology.q == 2**-12
    result = step.run(p, workers=1)
    assert result.delivered[0, 0] == 4096


def test_power_selection_keeps_the_exact_binary64_ratio_bound():
    # binary64(1/3) * 1.5 is exactly 1/2 - 2^-55; rounding the bound to float
    # would admit q=1/2. The exact comparison requires q=1/4 and six units.
    p = bound(
        t3api.ForwardingModel(t3api.ShortestPaths()),
        capacity=100,
        volume=1.5,
        precision=1 / 3,
    )
    r = p.units_report
    assert r.input_bound.q_upper_bound == F(2**54 - 1, 2**55)
    assert (r.q, r.limited_by, r.target_met, r.input_bound.met, r.split_bound.met) == (
        0.25,
        "input",
        True,
        True,
        True,
    )
    assert r.achieved_precision == F(1, 6)
    units = int(PlacementQuery("d").run(p, workers=1).delivered[0, 0])
    assert units == 6
    assert units * r.q == 1.5


def two_sources():
    return Network(("a", "b", "c"), (0, 1), (2, 2), (1, 1), (1, 1))


def test_pooled_set_has_one_tunnel_head():
    # L=7, floor=15/4. The pooled set has t=16 and Gamma=79/4.
    ds = (Demand("d", 1, Flow((0, 1), (2,)), forwarding=declared(TE16)),)
    p = prepare(two_sources(), demands={"d": ds}, units=UnitsSettings(precision=0.5))
    b = p.units_report.split_bound
    assert (p.q, b.nodes, b.directed_links, b.group, b.count, b.tunnels, b.demands) == (
        F(1, 64),
        3,
        4,
        ("demands", "d"),
        F(79, 4),
        16,
        0,
    )


def test_each_capacity_pair_forms_its_own_count_group():
    # Two singleton pairs each have t=16, not a combined t=32.
    # Two singleton pairs each have t=16.
    step = CapacityQuery((Flow((0,), (2,)), Flow((1,), (2,))), declared(TE16))
    p = prepare(two_sources(), queries=(step,), units=UnitsSettings(precision=0.5))
    b = p.units_report.split_bound
    assert (p._topology.q, b.group, b.count, b.demands, b.tunnels) == (
        1 / 64,
        ("queries", 0),
        F(79, 4),
        0,
        16,
    )


def test_explicit_equal_source_allocation_counts_like_the_default():
    # Pairwise expansion makes two ECMP leaves: Gamma=2*(15/4), q=1/16.
    policy = ForwardingModel(ShortestPaths(source_allocation="equal"))
    ds = (
        Demand(
            "e",
            1,
            Split((Flow((0,), (2,)), Flow((1,), (2,)))),
            forwarding=declared(policy),
        ),
    )
    p = prepare(two_sources(), demands={"e": ds}, units=UnitsSettings(precision=0.5))
    b = p.units_report.split_bound
    assert (p._topology.q, b.group, b.count, b.demands, b.tunnels) == (
        1 / 16,
        ("demands", "e"),
        F(15, 2),
        2,
        0,
    )


def test_a_declaration_selecting_no_source_adds_no_leaf():
    ds = (
        Demand(
            "a",
            1,
            Flow((0,), (2,)),
            forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
        ),
        Demand(
            "absent",
            1,
            Unplaced("empty_selection"),
            forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
        ),
    )
    p = prepare(two_sources(), demands={"f": ds}, units=UnitsSettings(precision=0.5))
    b = p.units_report.split_bound
    assert (p._topology.q, b.group, b.count, b.demands, b.tunnels) == (
        1 / 8,
        None,
        F(15, 4),
        0,
        0,
    )


def test_resolution_floor_when_the_input_bound_is_just_below_it():
    # p*v = 3*2^-34 lies strictly between half the minimum q and q.
    p = bound(
        t3api.ForwardingModel(t3api.ShortestPaths()), volume=3 * 2.0**-33, precision=0.5
    )
    r = p.units_report
    assert (
        r.q,
        r.limited_by,
        r.input_bound.q_upper_bound,
        r.input_bound.met,
        r.target_met,
    ) == (2.0**-32, "resolution_floor", F(3, 2**34), False, False)


def prepared_placement(network, q, demands, *, precision=0.001, **query_options):
    p = prepare(network, demands={"d": demands}, units=UnitsSettings(q, precision))
    assert p._topology.q == q
    result = PlacementQuery("d", **query_options).run(
        p,
        workers=1,
        outputs=t3api.Outputs(plan=True, drops_by_edge=True),
    )
    return p, result


def boundary_rows(result):
    return placement_readings(result._prepared, "d", result).rows


def test_expanded_parent_rounding_is_distinct_from_direct_leaf_conversion():
    net = network_of(tuple((f"S{i}", "T", 1000, 1) for i in range(6)))
    split = Split(tuple(Flow((i,), (6,)) for i in range(6)))
    _, result = prepared_placement(
        net,
        1 / 8,
        (
            Demand(
                "d", 1, split, forwarding=t3api.ForwardingModel(t3api.ShortestPaths())
            ),
        ),
        precision=0.1,
    )
    units = tuple(r.result.delivered for r in boundary_rows(result))
    # Eight rounded parent units are apportioned over six independent pairs.
    assert units == (2, 2, 1, 1, 1, 1)
    assert F(units[0], 8) - F(1, 6) == F(1, 12) > F(1, 16)


def test_scaled_product_rounds_once_after_exact_multiplication():
    alpha = float(1 - F(1, 2**28) + F(1, 2**53))
    p, result = prepared_placement(
        line(2**28 + 1),
        2**-31,
        load(ECMP, volume=2**28 + 1),
        precision=2**-57,
        scale=alpha,
    )
    physical = F(boundary_rows(result)[0].result.delivered) * F(p._topology.q)
    # Before rounding, the exact product is 2^28 + 234881025 / 2^53.
    # The excess in units is 234881025 / 2^22, strictly between 56 and 57.
    assert physical == 2**28 + 57 * F(p._topology.q)
    assert F(alpha * float(2**28 + 1)) == 2**28
    exact = F(alpha) * (2**28 + 1)
    assert 0 <= physical - exact < F(p._topology.q)


def test_many_rounded_requests_change_the_later_residual():
    net = network_of((("S", "T", 10, 1), ("U", "V", 1, 1)))
    prior = load(
        *([t3api.ForwardingModel(t3api.CentralizedTE("optimized"))] * 1000),
        volume=1051 / 131072,
    )
    p, result = prepared_placement(
        net,
        2**-16,
        (
            *prior,
            Demand(
                "last",
                10,
                Flow((0,), (1,)),
                forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
                priority=1,
            ),
        ),
    )
    units = [r.result.delivered for r in boundary_rows(result)]
    assert units[:-1] == [526] * 1000
    assert units[-1] == 129360
    proportional_units = (F(10) - 1000 * F(1051, 131072)) / F(p._topology.q)
    assert proportional_units == 129860
    assert proportional_units - units[-1] == 500


def test_declared_finite_maxflow_offer_is_not_the_uncapped_maximum():
    question = CapacityQuery(PAIR, OPTIMIZED, offer=1)
    p = prepare(line(100), queries=(question,), units=UnitsSettings(2**-9))
    assert question.run(p, workers=1).delivered[0, 0] == 512
    uncapped = CapacityQuery(PAIR, OPTIMIZED).run(p, workers=1)
    assert uncapped.delivered[0, 0] == 51200


def test_repeated_supplied_dags_retain_separate_rounding():
    q = 2**-14
    net = network_of(
        tuple(("a", dest, 100, 1) for dest in "bc" for _ in range(10))
        + (("b", "d", 1, 1), ("c", "d", 100, 1))
    )
    p = prepare(net, units=UnitsSettings(q))
    refs = tuple(
        t3api.DirectedLink(i, int(sender)) for i, sender in enumerate(net.link_source)
    )
    model = t3api.ForwardingModel(
        t3api.PinnedRoutes(("copies",) * 100),
        routes={"copies": t3api.RouteSpec(head=0, support="dag")},
        supports={"dag": refs},
    )
    result = CapacityQuery((Flow((0,), (3,)),), model, offer=20).run(p, workers=1)
    delivered = result.delivered[0, 0]
    # Half of proportional traffic crosses capacity one: fluid delivery is two.
    assert F(delivered) * F(q) == F(253, 128)
    assert F(2) - F(delivered) * F(q) == F(3, 128)


def test_lossy_weighted_delivery_has_no_equal_split_certificate():
    offer = 24458019
    net = network_of((("s", "t", 2 * offer, 1),) + (("s", "t", 24000.5, 1),) * 19)
    p = prepare(net, units=UnitsSettings(1))
    refs = tuple(
        (ref, 1000 if ref.link == 0 else 1) for ref in p._topology._edge_id_by_ref
    )
    config = t3api.ForwardingModel(
        t3api.ShortestPaths(allocation="weighted", edge_weights="unequal"),
        weights={"unequal": refs},
    )
    result = CapacityQuery(PAIR, declared(config), offer=offer).run(p, workers=1)
    delivered = result.delivered[0, 0]
    assert delivered == 24001 * 1000 + 19 * 24000
    proportional = F(offer * 1000, 1019) + 19 * F(48001, 2)
    assert delivered - proportional == F(-2019361, 2038)


def test_uncontrolled_priority_sharing_is_integer_apportionment():
    ds = tuple(
        Demand(
            f"d|{i}",
            v,
            Flow((0,), (1,)),
            forwarding=t3api.ForwardingModel(t3api.ShortestPaths(), admission="none"),
        )
        for i, v in enumerate((5, 1, 1))
    )
    _, result = prepared_placement(line(3), 1, ds)
    delivered = tuple(r.result.delivered for r in boundary_rows(result))
    assert delivered == (3, 0, 0)
    assert tuple(
        F(a) - F(3 * v, 7) for a, v in zip(delivered, (5, 1, 1), strict=True)
    ) == (F(6, 7), F(-3, 7), F(-3, 7))


def test_controller_weights_change_when_the_graph_quantum_changes():
    links = (("S", "X1", 100), ("S", "X2", 100), ("X1", "T", 30.0012), ("X2", "T", 10))
    actual = []
    for q in (1, 1 / 1024):
        cfg = controller_inputs(
            links, "^X", "^(S|T)$", (controller_demand("^S$", "^T$", 40),), q=q
        )
        p = cfg.prepare()
        actual.append(
            tuple(
                m.weight
                for m in p.rosters["d"].controller_tables[0].programmed[0].members
            )
        )
    assert actual == [(3, 1), (30721, 10240)]


def test_max_scale_limit_stops_before_the_proportional_threshold():
    p = prepare(line(10), demands={"d": load(ECMP)}, units=UnitsSettings(1 / 512))
    (answer,) = run_scale(MaxScaleQuery("d"), p, up_to=1)
    assert (answer.scale, answer.stop_reason) == (F(1), "up_to")
    assert F(10) / F(p.rosters["d"]._expansion_template[0].physical_volume) == 10
