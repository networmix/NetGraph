"""Grid bounds and proofs, including feasibility that is not downward closed."""

from fractions import Fraction as F
from random import Random
from unittest.mock import patch

import pytest

import ngraph as ng
from ngraph.analysis import max_scale
from ngraph.analysis.max_scale import MaxScaleQuery, _excused_leaves, _totals
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand, Split, Unplaced
from tests.prepared import prepare, run_scale

ONE = UnitsSettings(1)
SP = ng.ForwardingModel(ng.ShortestPaths())
AB = ng.Flow((0,), (1,))
QUERY = MaxScaleQuery("d")


def _line(capacity, rate, forwarding=SP):
    return prepare(
        Network(("a", "b"), (0,), (1,), (capacity,), (1,)),
        units=ONE,
        demands={"d": (Demand("demand", rate, AB, forwarding),)},
    )


def test_adjacent_grid_probe_proves_off_grid_limit():
    (answer,) = run_scale(QUERY, _line(7, 3), resolution=F(1, 2))
    assert answer.scale == 2 and answer.stop_reason == "resolution"
    assert answer.bound == F(5, 2)
    best = answer.history[answer.best_probe]
    assert best.scale == 2 and best.totals.delivered_units == 6
    above = next(p for p in answer.history if p.scale == F(5, 2))
    assert above.outcome == "infeasible"
    assert above.totals.reference_request_units == 8
    assert above.totals.delivered_units == 7


@pytest.mark.parametrize(
    ("bottleneck", "placement_limit"), [(999_998, 4), (999_995, 8), (2, 35)]
)
def test_fixed_routes_limit_placements_near_and_far_from_cut(
    bottleneck, placement_limit
):
    units = 1_000_000
    net = Network(
        tuple("abct"), (0, 1, 2), (1, 2, 3), (units, bottleneck, units), (1, 1, 1)
    )
    demand = Demand("demand", units, ng.Flow((0,), (3,)), SP)
    graph = prepare(net, demands={"d": (demand,)}, units=ONE)
    with patch.object(max_scale, "_place", wraps=max_scale._place) as place:
        (answer,) = run_scale(QUERY, graph, resolution=F(1, units))
    assert answer.scale == F(bottleneck, units)
    assert answer.bound == F(bottleneck + 1, units)
    above = next(p for p in answer.history if p.scale == answer.bound)
    assert above.outcome == "infeasible"
    assert above.totals.reference_request_units == bottleneck + 1
    assert above.totals.delivered_units == bottleneck
    assert place.call_count <= placement_limit


def test_fixed_routes_bisect_offers_even_on_a_very_fine_grid():
    net = Network(tuple("abct"), (0, 1, 2), (1, 2, 3), (100, 2, 100), (1, 1, 1))
    demand = Demand("demand", 1, ng.Flow((0,), (3,)), SP)
    graph = prepare(net, demands={"d": (demand,)}, units=ONE)
    resolution = F(1, 2**1400)
    (answer,) = run_scale(QUERY, graph, resolution=resolution)
    assert answer.scale == 2 and answer.bound == 2 + resolution
    assert len(answer.history) <= 12
    assert (
        next(p for p in answer.history if p.scale == answer.bound).outcome
        == "infeasible"
    )


def test_fixed_routes_grow_stride_across_interleaved_offer_boundaries():
    net = Network(
        tuple("abctxy"), (0, 1, 2, 4), (1, 2, 3, 5), (1000, 2, 1000, 1000), (1, 1, 1, 1)
    )
    resolution = F(1, 2**3000)
    rows = (
        Demand("first", 1, ng.Flow((0,), (3,)), SP),
        Demand("second", 1 - resolution, ng.Flow((4,), (5,)), SP),
    )
    graph = prepare(net, demands={"d": rows}, units=ONE)
    (answer,) = run_scale(QUERY, graph, resolution=resolution)
    assert answer.scale == 2 and answer.bound == 2 + resolution
    assert len(answer.history) <= 24
    above = next(p for p in answer.history if p.scale == answer.bound)
    assert above.totals.reference_shortfall_units == 1


def test_search_does_not_assume_feasibility_is_downward_closed():
    edges = ((0, 1, 1), (1, 2, 1), (2, 3, 1), (0, 2, 3), (1, 3, 3))
    net = Network(
        tuple("abcd"),
        tuple(a for a, _, _ in edges),
        tuple(b for _, b, _ in edges),
        ((4, 0),) * len(edges),
        tuple(cost for _, _, cost in edges),
    )
    te = ng.ForwardingModel(ng.CentralizedTE("optimized"))
    demands = (
        Demand("high", 4, ng.Flow((0,), (3,)), te, priority=0),
        Demand("next", 2, ng.Flow((1,), (2,)), te, priority=1),
    )
    graph = prepare(net, demands={"d": demands}, units=ONE)
    # At scale 1, the first demand uses the middle edge, leaving none
    # for the second. At 2, the first fills both routes, freeing that edge.
    assert PlacementQuery("d", 1).run(graph).delivered.tolist() == [[4, 0]]
    (answer,) = run_scale(QUERY, graph, resolution=1)
    assert answer.scale == 2
    assert answer.best.delivered.tolist() == [[8, 4]]
    assert [(p.scale, p.outcome) for p in answer.history] == [
        (3, "infeasible"),
        (2, "feasible"),
    ]


def test_available_capacity_tie_can_make_a_larger_offer_fit():
    net = Network(("s", "t"), (0, 0), (1, 1), ((24, 0), (15, 0)), (1, 1))
    pinned = ng.ForwardingModel(
        ng.PinnedRoutes(("first",)), routes={"first": ng.RouteSpec(head=0, links=(0,))}
    )
    available = ng.ForwardingModel(
        ng.ShortestPaths(tie_break="higher_available_capacity", parallel_edges=False)
    )
    demands = (
        Demand("first", 2, AB, pinned, priority=0),
        Demand("middle", 3, AB, available, priority=1),
        Demand("last", 2, AB, pinned, priority=2),
    )
    graph = prepare(net, demands={"d": demands}, units=ONE)
    assert PlacementQuery("d", 4).run(graph).delivered.tolist() == [[8, 12, 4]]
    (answer,) = run_scale(QUERY, graph, resolution=1)
    assert answer.scale == 5
    assert answer.best.delivered.tolist() == [[10, 15, 10]]
    assert next(p for p in answer.history if p.scale == 6).outcome == "infeasible"


@pytest.mark.parametrize(
    "mode",
    ["equal", "weights", "snapshot", "routes", "lossy", "excused", "optimized", "mesh"],
)
def test_search_matches_every_small_grid_step(mode):
    rng = Random(231)
    ends = ((0, 2), (1, 2), (2, 3), (2, 3), (2, 4), (3, 5), (4, 5))
    refs = tuple(ng.DirectedLink(i, a) for i, (a, _) in enumerate(ends))
    for seed in range(7):
        caps = (60, 60, *(rng.randrange(2, 9) for _ in range(3)), 60, 60)
        net = Network(
            tuple("abxuvt"),
            tuple(a for a, _ in ends),
            tuple(b for _, b in ends),
            tuple((cap, 0) for cap in caps),
            (1,) * len(ends),
        )
        policy = SP
        if mode == "weights":
            policy = ng.ForwardingModel(
                ng.ShortestPaths("weighted", edge_weights="w"),
                weights={"w": tuple(zip(refs[2:5], (0, 3, 7), strict=True))},
            )
        elif mode == "lossy":
            policy = ng.ForwardingModel(ng.ShortestPaths("weighted"), admission="none")
        elif mode == "snapshot":
            policy = ng.ForwardingModel(
                ng.PinnedDAG(
                    "selection",
                    allocation="weighted",
                    residual=tuple((min(cap - 1, 3), 0) for cap in caps),
                ),
                supports={"selection": refs},
            )
        elif mode == "routes":
            policy = ng.ForwardingModel(
                ng.PinnedRoutes(("up", "down")),
                routes={
                    "up": ng.RouteSpec(links=(0, 2, 5), weight=4),
                    "down": ng.RouteSpec(links=(0, 4, 6), weight=1),
                },
            )
        elif mode == "optimized":
            policy = ng.ForwardingModel(ng.ShortestPaths("optimized"))
        start = (0, 1) if mode != "routes" else (0,)
        other_policy = (
            ng.Mesh("mesh", 1, ng.CentralizedTE("optimized"))
            if mode == "mesh"
            else policy
        )
        rows = (
            Demand("first", rng.randrange(1, 4), ng.Flow(start, (5,)), policy),
            Demand(
                "second",
                F(rng.randrange(1, 8), 3),
                ng.Flow((1,) if mode == "excused" else start, (5,)),
                other_policy,
                priority=seed % 2,
            ),
        )
        graph = prepare(net, demands={"d": rows}, units=ONE)
        case = (
            ng.Case(nodes=(1,))
            if mode == "excused"
            else ng.Case(capacities={refs[2]: caps[2] - 1})
        )
        (answer,) = run_scale(QUERY, graph, cases=(case,), resolution=1, up_to=30)
        mask = _excused_leaves(graph.rosters["d"].leaves, frozenset(case.nodes))
        exhaustive = {
            step: _totals(PlacementQuery("d", step).run(graph, cases=(case,)), 0, mask)
            for step in range(1, 31)
        }
        scale = max(
            (step for step, totals in exhaustive.items() if totals.feasible), default=0
        )
        assert answer.scale == (scale or None)
        assert scale < 30 and answer.stop_reason == "resolution"
        by_scale = {probe.scale: probe for probe in answer.history}
        assert by_scale[scale + 1].totals == exhaustive[scale + 1]
        assert all(probe.totals == exhaustive[probe.scale] for probe in answer.history)
        if answer.best is not None:
            assert _totals(answer.best, 0, mask) == exhaustive[scale]
        if mode in ("optimized", "mesh"):
            ceiling = answer.history[0].scale
            assert answer.bound == (None if ceiling == 30 else ceiling)
            assert all(
                not exhaustive[step].feasible for step in range(int(ceiling), 31)
            )
        else:
            assert answer.bound == scale + 1
            assert len(answer.history) < 12


def test_split_capacity_bound_includes_whole_unit_remainders():
    net = Network(("s", "a", "b"), (0, 0), (1, 2), (3, 2), (1, 1))
    demand = Demand("demand", 1, Split((AB, ng.Flow((0,), (2,)))), SP)
    graph = prepare(net, demands={"d": (demand,)}, units=ONE)
    (answer,) = run_scale(QUERY, graph, resolution=1)
    assert answer.scale == 5
    assert answer.best.reference.tolist() == [3, 2]
    assert answer.history[0].scale == 6
    assert not answer.history[0].totals.feasible


def test_empty_case_axis_and_repeated_case_order():
    graph = _line(600, 300)
    down = ng.Case(links=(0,))
    cases = (down, ng.Case(), down)
    answers = run_scale(QUERY, graph, cases=cases, resolution=F(1, 2), workers=2)
    assert tuple(value.scale for value in answers) == (None, 2, None)
    for value in (answers[0], answers[2]):
        assert value.stop_reason == "resolution"
        (first,) = value.history
        assert value.bound == first.scale == F(1, 2)
        assert first.outcome == "infeasible"
    assert run_scale(QUERY, graph, cases=()) == ()


def test_case_capacity_reduction_tightens_the_directed_cut():
    graph = _line(600, 1)
    case = ng.Case(capacities={ng.DirectedLink(0, 0): 2})
    (answer,) = run_scale(QUERY, graph, cases=(case,), resolution=1)
    assert answer.scale == 2 and answer.bound == 3
    rejected, accepted = answer.history
    assert (rejected.scale, rejected.outcome) == (3, "infeasible")
    assert rejected.totals.reference_request_units == 3
    assert accepted.totals.delivered_units == rejected.totals.delivered_units == 2


def test_discarded_parent_range_still_proves_the_adjacent_grid_boundary():
    graph = prepare(
        Network(("a", "b"), (), (), (), ()),
        demands={"d": (Demand("discard", 3, Unplaced("filtered"), SP),)},
        units=ONE,
    )
    (unbounded,) = run_scale(QUERY, graph, resolution=1)
    assert unbounded.stop_reason == "unbounded" and unbounded.failure is None
    assert unbounded.best is unbounded.scale is unbounded.bound is None
    (limited,) = run_scale(QUERY, graph, resolution=1, up_to=2**61)
    assert limited.scale == (2**62 - 1) // 3
    assert limited.stop_reason == "offer_range" and limited.bound is None
    next_probe = next(p for p in limited.history if p.scale == limited.scale + 1)
    assert next_probe.outcome == "range"
    assert next_probe.range_refusal.units == 2**62 + 2


def test_case_metrics_and_last_resort_apply_inside_every_probe():
    net = Network(
        ("a", "b", "c", "d"), (0, 1, 0, 2), (1, 3, 2, 3), (8, 8, 2, 2), (1, 1, 2, 2)
    )
    demand = Demand("ad", 1, ng.Flow((0,), (3,)), SP)
    graph = prepare(net, demands={"d": (demand,)}, units=ONE)
    cases = (
        ng.Case(),
        ng.Case(metrics={0: 9}),
        ng.Case(last_resort=ng.Elements(links=(0,))),
    )
    answers = run_scale(QUERY, graph, cases=cases, resolution=1, up_to=4)
    assert tuple(a.scale for a in answers) == (4, 2, 2)
    for answer, case in zip(answers, cases, strict=True):
        assert answer.best.cases == (case,)


def test_amount_range_at_first_grid_factor_is_a_proof_of_no_scale():
    (answer,) = run_scale(QUERY, _line(1, 2**61), resolution=2)
    assert (
        answer.scale is None
        and answer.stop_reason == "offer_range"
        and answer.bound is None
    )
    (probe,) = answer.history
    assert (probe.scale, probe.outcome) == (2, "range")
    assert (
        probe.range_refusal.value,
        probe.range_refusal.q,
        probe.range_refusal.units,
    ) == (2**62, 1, 2**62)


def test_failed_grid_probe_does_not_certify_an_earlier_fit(monkeypatch):
    from ngraph.analysis import max_scale

    original = max_scale._place

    def fail(prepared, query, *args, **kwargs):
        from dataclasses import replace

        result = original(prepared, query, *args, **kwargs)
        if query.scale == 3:
            return replace(
                result,
                failures={
                    0: ng.ForwardingFailure(
                        "loss_iteration", "test convergence failure"
                    )
                },
            )
        return result

    monkeypatch.setattr(max_scale, "_place", fail)
    (answer,) = run_scale(QUERY, _line(7, 3), resolution=1)
    assert answer.scale is answer.best is answer.stop_reason is None
    assert answer.failure.message == "test convergence failure"
    assert answer.history[0].outcome == "failed"


@pytest.mark.parametrize("reverse", [False, True])
def test_shared_end_capacity_counts_only_edges_crossing_the_set(reverse):
    network = Network(
        tuple("ABXTU"),
        (0, 0, 2, 2),
        (1, 2, 3, 4),
        (100, 3, 10, 10),
        (1, 1, 1, 1),
    )
    # A and B have an internal 100-unit link. All traffic between their
    # set and T or U crosses the three-unit A-X link. At 3/2 each leaf
    # needs two units, so the common cut allows at most scale 1.
    demands = tuple(
        Demand(
            str(other),
            1,
            ng.Flow((other,), (0, 1)) if reverse else ng.Flow((0, 1), (other,)),
            SP,
        )
        for other in (3, 4)
    )
    graph = prepare(network, demands={"d": demands}, units=ONE)
    (answer,) = run_scale(QUERY, graph, resolution=F(1, 2))
    assert answer.scale == 1
    assert answer.bound == F(3, 2)
    assert [(probe.scale, probe.outcome) for probe in answer.history] == [
        (F(3, 2), "infeasible"),
        (1, "feasible"),
    ]


def test_shared_cut_lower_bound_preserves_split_remainders():
    net = Network(tuple("SXAB"), (0, 1, 1), (1, 2, 3), (3, 10, 10), (1, 1, 1))
    demand = Demand("demand", 1, Split((ng.Flow((0,), (2,)), ng.Flow((0,), (3,)))), SP)
    graph = prepare(net, demands={"d": (demand,)}, units=ONE)
    (answer,) = run_scale(QUERY, graph, resolution=F(1, 4))
    # Three units divide into 2 and 1, not two shares of 2. At 13/4
    # the parent needs four units, exceeding the three-unit common cut.
    assert answer.scale == 3 and answer.bound == F(13, 4)
    assert answer.best.reference.tolist() == [2, 1]
    assert answer.history[0].totals.reference_request_units == 4


def test_search_shares_only_the_order_and_exact_offers_across_cases():
    from ngraph.analysis import placement

    graph = _line(8, 3)
    cases = (ng.Case(), ng.Case(capacities={0: 7}))
    with (
        patch.object(
            placement, "_priority_order", wraps=placement._priority_order
        ) as order,
        patch.object(
            placement, "scaled_expansion", wraps=placement.scaled_expansion
        ) as expand,
    ):
        answers = run_scale(QUERY, graph, cases=cases, resolution=F(1, 2), workers=1)
    assert [a.scale for a in answers] == [F(5, 2), 2]
    assert [a.best.cases for a in answers] == [(case,) for case in cases]
    assert order.call_count == 1
    scales = [call.args[1] for call in expand.call_args_list]
    assert len(set(scales)) == len(scales)
    assert len(scales) < sum(len(a.history) for a in answers)


def test_scale_cache_evicts_and_never_reuses_a_range_refusal():
    from ngraph.analysis.placement import _ScaleRosters

    graph = _line(8, 3)
    rosters = _ScaleRosters(graph, graph.rosters["d"])
    first = rosters.expand(F(1, 3))
    assert rosters.expand(F(2, 6)) is first
    assert rosters.expand(F(1, 3) + F(1, 2**100)) != first
    for scale in range(1, 40):
        rosters.expand(F(scale))
    assert rosters.expand.cache_info().currsize == 32
    again = rosters.expand(F(1, 3))
    assert again is not first and again == first
    for _ in range(2):
        with pytest.raises(ng.UnitRangeError) as error:
            rosters.expand(F(2**61))
        assert error.value.units == 3 * 2**61
    assert rosters.expand.cache_info().hits == 1


def test_ecmp_probe_preserves_complete_history_loads_and_next_refusal():
    import netgraph_core as ngc
    import numpy as np

    graph = _line(7, 3, ng.ForwardingModel(ng.ShortestPaths(), admission="none"))
    reduced = ng.Case(capacities={ng.DirectedLink(0, 0): 2})
    cases = (ng.Case(), reduced, ng.Case(links=(0,)), reduced)

    def answer():
        return run_scale(
            QUERY,
            graph,
            cases=cases,
            resolution=F(1, 2),
            outputs=ng.Outputs(loads=True),
            workers=4,
        )

    with patch("ngraph.analysis.placement.ecmp_probe", return_value=None):
        expected = answer()
    with patch.object(ngc, "place_cases", wraps=ngc.place_cases) as native:
        actual = answer()
    assert native.call_count == sum(len(r.history) for r in expected)
    for result, baseline in zip(actual, expected, strict=True):
        assert result.history == baseline.history
        assert result.scale == baseline.scale
        assert result.best_probe == baseline.best_probe
        assert result.stop_reason == baseline.stop_reason
        assert result.bound == baseline.bound
        if result.best is None:
            assert baseline.best is None
            continue
        assert result.best.cases == baseline.best.cases
        assert result.best.outputs.drops_by_edge is None
        np.testing.assert_array_equal(
            result.best.outputs.loads, baseline.best.outputs.loads
        )
        np.testing.assert_array_equal(
            result.best.outputs.scope_loads, baseline.best.outputs.scope_loads
        )


def _two_priorities():
    # The first parallel edge gets a remainder separately from each demand.
    network = Network(
        ("s", "a", "b", "t"), (0, 1, 1, 2), (1, 2, 2, 3), (100, 7, 100, 100), (1,) * 4
    )
    policy = ng.ForwardingModel(ng.ShortestPaths(), admission="none")
    rows = tuple(
        Demand(name, 1, ng.Flow((0,), (3,)), policy, priority=i)
        for i, name in enumerate(("first", "second"))
    )
    return prepare(network, units=ONE, demands={"d": rows})


def test_full_load_bound_respects_each_remainder_priority_and_case():
    cases = (
        ng.Case(),
        ng.Case(capacities={ng.DirectedLink(2, 1): 3}),
        ng.Case(capacities={1: 0}),
        ng.Case(links=(1, 2)),
    )
    graph = _two_priorities()
    results = run_scale(QUERY, graph, cases=cases, resolution=1)
    assert [r.scale for r in results] == [6, 3, 50, None]
    for result in results:
        k = result.scale or 0
        assert result.bound == k + 1
        assert [(p.scale, p.outcome) for p in result.history] == (
            [(k + 1, "infeasible")] + ([(k, "feasible")] if k else [])
        )
    for limit in (4, 6, 9):
        (answer,) = run_scale(QUERY, graph, resolution=1, up_to=limit)
        assert answer.scale == min(6, limit)
        assert all(p.scale <= limit for p in answer.history)
        assert answer.stop_reason == ("up_to" if limit <= 6 else "resolution")


@pytest.mark.parametrize("guess", [0, 3, 9, 10**50])
def test_unconfirmed_ecmp_hint_restores_the_original_search(guess):
    graph = _two_priorities()
    with patch.object(max_scale, "ecmp_scale_hint", return_value=None):
        (base,) = run_scale(QUERY, graph, resolution=1)
    with patch.object(max_scale, "ecmp_scale_hint", return_value=guess) as hint:
        (answer,) = run_scale(QUERY, graph, resolution=1)
    hint.assert_called_once()
    assert answer.history == base.history
    assert answer.scale == base.scale == 6
    assert answer.best_probe == base.best_probe
    assert answer.bound == base.bound
    assert answer.best.scale == answer.scale


def test_ecmp_bound_can_cross_a_plateau_of_equal_loads():
    (result,) = run_scale(QUERY, _two_priorities(), resolution=F(1, 100))
    assert result.scale == 6 and result.bound == F(601, 100)
    assert len(result.history) == 2


def test_excused_ecmp_offer_can_still_limit_the_numeric_range():
    network = Network(("s", "a", "t"), (0, 1), (1, 2), (100, 100), (1, 1))
    policy = ng.ForwardingModel(ng.ShortestPaths(), admission="none")
    rows = (
        Demand("live", 1, AB, policy),
        Demand("excused", 2**60, ng.Flow((1,), (2,)), policy),
    )
    graph = prepare(network, units=ONE, demands={"d": rows})
    (answer,) = run_scale(QUERY, graph, cases=(ng.Case(nodes=(2,)),), resolution=1)
    assert answer.scale == 3 and answer.bound is None
    assert answer.stop_reason == "offer_range"
    assert any(p.scale == 4 and p.outcome == "range" for p in answer.history)
