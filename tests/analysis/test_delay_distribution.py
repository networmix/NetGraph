"""Path-delay readings use delivery on the case that actually ran."""

from fractions import Fraction as F
from itertools import permutations
from random import Random
from types import SimpleNamespace

import numpy as np
import pytest
from netlab_model import PathCostBin, PathDelayBin

import ngraph as ng
from ngraph.analysis import delays
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.analysis.test_final_path_attribution import (
    BASE,
    D,
    _cost,
    _prepare,
)
from tests.prepared import prepare as ng_prepare
from tests.prepared import run_scale

DELAY = ng.Outputs(delay_distribution=True)
BOTH = ng.Outputs(cost_distribution=True, delay_distribution=True)


def _run(p, cases=BASE, outputs=DELAY):
    return PlacementQuery("d").run(p, cases=cases, workers=1, outputs=outputs)


def _bins(p, cases=BASE, outputs=DELAY):
    return [
        cell.bins for cell in _run(p, cases, outputs).outputs.delay_distribution[:, 0]
    ]


def _expected(*pairs):
    return tuple(PathDelayBin(F(delay), n) for delay, n in pairs)


def _agrees(p, cases=BASE):
    result = _run(p, cases, BOTH)
    for (delay,), (cost,) in zip(
        result.outputs.delay_distribution,
        result.outputs.cost_distribution,
        strict=True,
    ):
        assert delay.kind == "delivered_by_path_delay"
        assert delay.bins == tuple(
            PathDelayBin(F(b.physical_path_cost), b.delivered_units) for b in cost.bins
        )


def _branch_loss():
    return _prepare(
        Network(
            tuple("SABT"),
            (0, 1, 0, 2),
            (1, 3, 2, 3),
            (10, 10, 10, 1),
            (1,) * 4,
            link_delay=(1, 2, 3, 5),
        ),
        (0,),
        (3,),
        4,
    )


def test_branch_loss_counts_only_delivery():
    p = _branch_loss()
    assert _bins(p) == [_expected((3, 2), (8, 1))]
    assert _cost(p) == (PathCostBin(2, 2, 3),)


def _shared_link():
    return _prepare(
        Network(
            tuple("ABMT"),
            (0, 1, 2),
            (2, 2, 3),
            (10, 10, 1),
            (1, 3, 1),
            link_delay=(1, 3, 1),
        ),
        (0, 1),
        (3,),
        2,
    )


def test_one_value_per_delivering_source_at_a_lossy_merge():
    p = _shared_link()
    assert _bins(p) == [_expected((2, 1))]
    _agrees(p)


def _trunk():
    return _prepare(
        Network(
            tuple("SABMUT"),
            (0, 1, 0, 2, 3, 4),
            (1, 3, 2, 3, 4, 5),
            (4,) * 6,
            (1,) * 6,
            link_delay=(1, 0, 4, 0, 1, 1),
        ),
        (0,),
        (5,),
        4,
    )


def test_lossless_trunk_preserves_classes():
    assert _bins(_trunk()) == [_expected((3, 2), (6, 2))]


def test_multiclass_trunk_with_loss_refuses_at_the_merge():
    with pytest.raises(ng.InputError) as found:
        PlacementQuery("d", scale=2).run(_trunk(), outputs=DELAY, workers=1)
    assert found.value.reason.startswith(
        "case 0: demand 'd': not-covered: node 'M' holds [4 at delay 1, 4 at delay 4]"
    )


def _stages(slow_exit):
    return _prepare(
        Network(
            tuple("SABMCDT"),
            (0, 0, 1, 2, 3, 3, 4, 5),
            (1, 2, 3, 3, 4, 5, 6, 6),
            (2, 1, 2, 1, 2, 1, 2, 1),
            (1,) * 8,
            link_delay=(1, 3, 0, 0, 2, slow_exit, 0, 0),
        ),
        (0,),
        (6,),
        3,
    )


@pytest.mark.parametrize("slow_exit,kind", [(5, "ambiguous"), (2, "not-covered")])
def test_one_source_two_splits_distinguishes_the_refusals(slow_exit, kind):
    p = _stages(slow_exit)
    cut = ng.Case(links=(1, 5))
    assert _bins(p, (cut,)) == [_expected((3, 2))]
    with pytest.raises(ng.InputError) as found:
        _run(p, (cut, ng.Case()))
    error = found.value
    assert error.path == ("outputs", "delay_distribution")
    assert error.value is True
    assert error.reason.startswith(f"case 1: demand 'd': {kind}: node 'M'")
    assert "2 at delay 1, 1 at delay 3" in error.reason
    if slow_exit == 5:
        assert "((3, 2), (8, 1))" in error.reason
        assert "((3, 1), (5, 1), (6, 1))" in error.reason
    else:
        assert "both fit" not in error.reason
    assert _cost(p) == (PathCostBin(4, 4, 3),)


def _read_bounds(p, limits, monkeypatch):
    from ngraph.analysis import placement

    publish = placement._publish
    result = []

    def project_count(work, workers, flags, cases, values, replay=False):
        def read():
            for case, evaluation in values:
                (draw,) = evaluation.rows
                result.extend(
                    delays._project_delay(
                        evaluation.topology,
                        work.prepared.network.link_delay,
                        draw,
                        bound=F(limit),
                    )
                    for limit in limits
                )
                yield case, evaluation

        return publish(work, workers, flags, cases, read(), replay)

    def unexpected(*args):
        pytest.fail("the bound must not construct a histogram cell")

    with monkeypatch.context() as context:
        context.setattr(placement, "_publish", project_count)
        context.setattr(delays, "DeliveredByPathDelay", unexpected)
        analysis = _run(
            p, outputs=ng.Outputs(edge_flows=True, by_source=True, plan=True)
        )
    assert analysis.outputs.delay_distribution is None
    return result


def _parallel_after_merge(
    *, last_capacity=5, last_delay=5, distinct=False, downstream=False
):
    # The diamond brings five units at 2 ms and five at 4 ms to M.
    starts = (0, 0, 1, 2, 3, 3)
    ends = (1, 2, 3, 3, 4, 5 if distinct else 4)
    capacity = (5, 5, 5, 5, 5, last_capacity)
    # The reverse directions have different delays even when the used directions agree.
    delays = (1, 2, 1, 2, (5, 11), (last_delay, 13))
    if distinct:
        # M sends five units each to U and V. U adds zero and V adds two
        # more on the way to T. Only the fast arrivals sent via U meet 7 ms.
        starts = (*starts, 4, 5)
        ends = (*ends, 6, 6)
        capacity = (*capacity, 5, 5)
        delays = (*delays, 0, 2)
    elif downstream:
        starts = (*starts, 4)
        ends = (*ends, 5)
        capacity = (*capacity, 9)
        delays = (*delays, 0)
    return _prepare(
        Network(
            tuple("SABMUVT" if distinct else "SABMUT"),
            starts,
            ends,
            capacity,
            (1,) * len(starts),
            link_delay=delays,
        ),
        (0,),
        (6,) if distinct else (5,) if downstream else (4,),
        10,
    )


def test_equal_parallel_directions_preserve_delay_classes(monkeypatch):
    p = _parallel_after_merge()
    assert _bins(p) == [_expected((7, 5), (9, 5))]
    assert _read_bounds(p, (7, 8), monkeypatch) == [5, 5]


@pytest.mark.parametrize(
    ("options", "bounds", "kind", "stop"),
    [
        ({"last_capacity": 4}, (4, 5), "not-covered", "M"),
        ({"last_delay": 7}, (0, 5), "ambiguous", "M"),
        ({"distinct": True}, (0, 5), "ambiguous", "M"),
        ({"downstream": True}, (4, 5), "not-covered", "U"),
    ],
    ids=("loss-at-merge", "different-delays", "different-next-nodes", "later-loss"),
)
def test_parallel_directions_stop_when_classes_cannot_be_followed(
    options, bounds, kind, stop, monkeypatch
):
    p = _parallel_after_merge(**options)
    (count,) = _read_bounds(p, (7,), monkeypatch)
    assert isinstance(count, delays._DelayRange)
    assert (count.lower, count.upper) == bounds
    assert count.detail.startswith(f"node {stop!r} holds")
    with pytest.raises(ng.InputError) as found:
        _bins(p)
    assert found.value.reason.startswith(
        f"case 0: demand 'd': {kind}: node {stop!r} holds"
    )
    if options.get("distinct"):
        assert "((7, 5), (11, 5)) and ((9, 10)) both fit" in found.value.reason


@pytest.mark.parametrize(
    ("limit", "expected"),
    [(2, 0), (4, (1, 2)), (5, 2), (8, 3)],
)
def test_bound_returns_count_or_reason_without_building_histograms(
    monkeypatch, limit, expected
):
    (value,) = _read_bounds(_stages(5), (limit,), monkeypatch)
    if isinstance(expected, tuple):
        assert isinstance(value, delays._DelayRange)
        assert (value.lower, value.upper) == expected
        assert value.detail.startswith("node 'M'")
    else:
        assert value == expected


def _feasible_delays(order, outgoing, target, injected):
    """Enumerate assignments to labelled link slots and drop the unused slots."""
    at = [[] for _ in order]
    for node, units in injected.items():
        at[node] = [F(0)] * units

    def assign(node):
        if node == target:
            yield tuple(sorted(at[node]))
            return
        arcs = outgoing.get(node, ())
        for arrivals in set(permutations(at[node])):
            offset = 0
            for arc in arcs:
                at[arc.end].extend(
                    delay + arc.delay for delay in arrivals[offset : offset + arc.units]
                )
                offset += arc.units
            yield from assign(node + 1)
            for arc in reversed(arcs):
                del at[arc.end][-arc.units :]

    return set(assign(0))


@pytest.mark.parametrize("compact", [False, True])
def test_delay_bounds_enclose_full_enumeration(compact, monkeypatch):
    if compact:
        steps = delays._delay_steps
        compacted = []

        def compact_steps(events, budget):
            rounded = steps(events, 2)
            compacted.append(len(rounded) < len(events))
            return rounded

        monkeypatch.setattr(delays, "_delay_steps", compact_steps)
    rng = Random(7801)
    order = range(7)
    diamonds = ((1, 2), (3,), (3,), (4, 5), (6,), (6,))
    uncertain = loss = 0
    for trial in range(90):
        # Two diamonds in series. Two units traverse different branches all
        # the way so every graph includes a merge after each split.
        ends = [list(destinations) for destinations in diamonds]
        shipped = [[1] * len(destinations) for destinations in ends]
        for start, end in ((0, 3), (1, 4), (2, 5), (3, 6)):
            if rng.randrange(2):
                ends[start].append(end)
                shipped[start].append(0)
        injected = {0: 2}
        delivered = 2
        for _ in range(rng.randrange(1, 4)):
            node = 0 if trial % 2 else rng.choice((0, 1, 3))
            injected[node] = injected.get(node, 0) + 1
            while node != 6 and rng.randrange(5):
                branch = rng.randrange(len(ends[node]))
                shipped[node][branch] += 1
                node = ends[node][branch]
            delivered += node == 6
        loss += sum(injected.values()) > delivered
        outgoing = {
            node: [
                delays._Arc(branch, end, F(rng.randrange(9), 2), units)
                for branch, (end, units) in enumerate(
                    zip(destinations, shipped[node], strict=True)
                )
                if units
            ]
            for node, destinations in enumerate(ends)
        }
        feasible = _feasible_delays(order, outgoing, 6, injected)
        assert feasible and all(len(row) == delivered for row in feasible)
        previous = (0, 0)
        for limit in (F(i, 2) for i in range(-1, 34)):
            counts = {sum(delay <= limit for delay in row) for row in feasible}
            uncertain += len(counts) > 1
            bounds = delays._within_bounds(
                order, outgoing, {6}, injected, delivered, limit
            )
            assert bounds is not None
            lo, hi = bounds
            assert 0 <= lo <= min(counts) <= max(counts) <= hi <= delivered
            assert previous[0] <= lo and previous[1] <= hi
            previous = bounds
    assert uncertain > 0 and loss > 0
    if compact:
        assert any(compacted)


def test_two_sources_cannot_witness_ambiguous_delivery():
    p = _prepare(
        Network(
            tuple("ABMCDT"),
            (0, 1, 2, 2, 3, 4),
            (2, 2, 3, 4, 5, 5),
            (2, 2, 2, 2, 1, 2),
            (1,) * 6,
            link_delay=(1, 3, 1, 1, 1, 4),
        ),
        (0, 1),
        (5,),
        4,
    )
    with pytest.raises(ng.InputError) as found:
        _run(p)
    assert found.value.reason.startswith("case 0: demand 'd': not-covered: node 'M'")
    assert "both fit" not in found.value.reason


def test_path_entries_keep_their_own_direction_across_a_sinkward_cycle():
    p = _prepare(
        Network(
            tuple("SABT"),
            (0, 0, 1, 1, 2),
            (1, 2, 2, 3, 3),
            (10,) * 5,
            (1,) * 5,
            link_delay=(1, 1, (2, 7), 1, 1),
        ),
        (0,),
        (3,),
        2,
        ng.ForwardingModel(
            ng.PinnedRoutes(("ab", "ba")),
            routes={
                "ab": ng.RouteSpec(nodes=(0, 1, 2, 3)),
                "ba": ng.RouteSpec(nodes=(0, 2, 1, 3)),
            },
        ),
    )
    assert _bins(p) == [_expected((4, 1), (9, 1))]
    assert _bins(p, (ng.Case(links=(1,)),)) == [_expected((4, 2))]
    assert _cost(p) == (PathCostBin(3, 3, 2),)


def test_pooled_entry_delay_ignores_virtual_ingress():
    p = _prepare(
        Network(("S0", "S1", "T"), (0, 1), (2, 2), (5, 5), (1, 1), link_delay=(1, 1)),
        (0, 1),
        (2,),
        10,
        ng.Mesh("gold", 2, ng.CentralizedTE("optimized")),
    )
    assert _bins(p) == [_expected((1, 10))]
    assert _cost(p) == (PathCostBin(2, 1, 10),)
    _agrees(p)


@pytest.mark.parametrize("allocation", ["equal", "weighted"])
def test_delay_answers_a_mixed_cost_prefix_tie(allocation):
    p = _prepare(
        Network(tuple("ABC"), (0, 0), (1, 2), (10, 10), (1, 11), link_delay=(1, 11)),
        (0,),
        (1, 2),
        10,
        ng.ForwardingModel(ng.ShortestPaths(allocation)),
    )
    cases = (ng.Case(), ng.Case(prefix_metrics={1: 10}))
    assert _bins(p, cases) == [_expected((1, 10)), _expected((1, 5), (11, 5))]
    with pytest.raises(ng.InputError) as refused:
        _run(p, cases, BOTH)
    assert refused.value.reason == (
        "case 1: demand 'd': shortest-path DAG does not give one actual cost per delivering source"
    )


def test_optimized_entries_settle_the_pairing():
    net = Network(
        tuple("SMT"),
        (0, 0, 1, 1),
        (1, 1, 2, 2),
        (2, 1, 2, 1),
        (1,) * 4,
        link_delay=(1, 3, 2, 5),
    )
    p = _prepare(net, (0,), (2,), 3, ng.ForwardingModel(ng.ShortestPaths("optimized")))
    assert _bins(p) == [_expected((3, 2), (8, 1))]
    assert _cost(p) == (PathCostBin(2, 2, 3),)
    with pytest.raises(ng.InputError, match="ambiguous"):
        _run(_prepare(net, (0,), (2,), 3))


def test_incomplete_pinned_entries_do_not_cover_support_delivery():
    net = Network(
        tuple("SMT"),
        (0, 1, 1),
        (1, 2, 2),
        (10, 10, 10),
        (1, 1, 2),
        link_delay=(1, 1, 2),
    )
    policy = ng.ForwardingModel(
        ng.PinnedRoutes(("fixed", "split")),
        supports={"both": (D(0, 0), D(1, 1), D(2, 1))},
        routes={
            "fixed": ng.RouteSpec(nodes=(0, 1, 2)),
            "split": ng.RouteSpec(head=0, support="both"),
        },
    )
    with pytest.raises(
        ng.InputError,
        match="case 0: demand 'd': not-covered: forwarding does not expose path entries",
    ):
        _run(_prepare(net, (0,), (2,), 4, policy))


def test_wcmp_and_installed_forwarding_are_out_of_scope():
    p = _prepare(
        Network(tuple("SAT"), (0, 1), (1, 2), (10, 10), (1, 1), link_delay=(1, 1)),
        (0,),
        (2,),
        4,
        ng.ForwardingModel(ng.WCMPController(igp_domain=(1,), bgp_edge=(0, 2))),
    )
    with pytest.raises(ng.InputError, match="case 0: demand 'd': not-covered: WCMP"):
        _run(p)

    p = _stages(5)
    source = _run(p, outputs=ng.Outputs(forwarding=True))
    with pytest.raises(
        ng.InputError, match="case 0: demand 'd': not-covered: installed"
    ):
        source.outputs.forwarding[0]._run(outputs=DELAY, workers=1)


def test_delay_is_owned_exact_and_unused_unless_requested(monkeypatch):
    huge = F(2**90 + 1, 3)
    column = np.array([[0, huge], [F(1, 3), 0]], dtype=object)
    net = Network(("T", "S", "M"), (2, 2), (1, 0), (10, 10), (1, 1), link_delay=column)
    column[:] = 99
    assert net.link_delay.tolist() == [[0, huge], [F(1, 3), 0]]
    with pytest.raises(ValueError):
        net.link_delay[0, 1] = 3
    with pytest.raises(ValueError):
        net.link_delay.setflags(write=True)
    p = _prepare(net, (1,), (0,), 1)
    result = _run(p)
    assert result.outputs.delay_distribution[0, 0].bins == _expected(
        (huge + F(1, 3), 1)
    )
    assert result.outputs.by_source is None
    assert result.outputs.edge_flows is None
    assert result.outputs.by_tunnel is None
    with pytest.raises(ValueError):
        result.outputs.delay_distribution[0, 0] = None

    def unexpected(*args):
        pytest.fail("delay projection ran without a delay request")

    monkeypatch.setattr(delays, "_project_delay", unexpected)
    assert _run(p, outputs=ng.Outputs()).outputs.delay_distribution is None


@pytest.mark.parametrize(
    ("value", "path"),
    [
        ([-1], ("link_delay", 0)),
        ([(0, np.inf)], ("link_delay", 0, 1)),
        ([True], ("link_delay", 0)),
        ([], ("link_delay",)),
        ([(0, 1, 2)], ("link_delay", 0)),
    ],
)
def test_rejects_bad_delay_column(value, path):
    with pytest.raises(ng.InputError) as found:
        Network(tuple("ST"), (0,), (1,), (10,), (1,), link_delay=value)
    assert found.value.path == path


@pytest.mark.parametrize("mode", ["placement", "scale", "replay"])
def test_missing_column_is_refused_before_any_case(monkeypatch, mode):
    from ngraph.analysis import max_scale, placement

    net = Network(tuple("ST"), (0,), (1,), (10,), (1,))
    p = _prepare(net, (0,), (1,), 1)
    assert _cost(p) == (PathCostBin(1, 1, 1),)

    def never_schedule(*args, **kwargs):
        pytest.fail("the delay column is missing, so no case should be prepared")

    if mode == "replay":
        (installed,) = _run(p, outputs=ng.Outputs(forwarding=True)).outputs.forwarding
        monkeypatch.setattr(placement, "resolve_cases", never_schedule)
        run = installed._run
    else:

        def run(*, outputs):
            if mode == "scale":
                return run_scale(MaxScaleQuery("d"), p, outputs=outputs)
            return PlacementQuery("d").run(p, outputs=outputs)

    monkeypatch.setattr(placement, "_placement_cases", never_schedule)
    monkeypatch.setattr(max_scale, "_placement_cases", never_schedule)
    with pytest.raises(ng.InputError) as found:
        run(outputs=DELAY)
    assert found.value.path == ("network", "link_delay")
    assert found.value.reason == "required for delivered path delay"
    assert found.value.value is None


def test_no_delivery_and_zero_delay():
    net = Network(tuple("ST"), (0,), (1,), (10,), (1,), link_delay=np.array([0]))
    assert _bins(_prepare(net, (0,), (1,), 0)) == [()]
    assert _bins(_prepare(net, (0,), (1,), 1), (ng.Case(links=(0,)),)) == [()]
    assert _bins(_prepare(net, (0,), (1,), 1)) == [_expected((0, 1))]


def test_comparison_uses_the_effective_directed_metric_and_physical_cost():
    p = _prepare(
        Network(
            tuple("SAT"),
            (1, 1, 0),
            (0, 2, 2),
            (10, 10, 10),
            ((2, 1), 2, 1),
            link_delay=((2, 3), 2, 1),
        ),
        (0,),
        (2,),
        4,
    )
    cases = (ng.Case(metrics={D(0, 0): 3}, links=(2,)),)
    _agrees(p, cases)
    assert _bins(p, cases, BOTH) == [_expected((5, 4))]
    # A metric override routes the traffic but cannot change a hop's delay.
    other_case = (ng.Case(metrics={D(0, 0): 1}, links=(2,)),)
    assert _bins(p, other_case, BOTH) == [_expected((5, 4))]
    assert _cost(p, other_case) == (PathCostBin(3, 3, 4),)


def test_typed_scale_keeps_cost_bins_and_refusals():
    p = _prepare(
        Network(tuple("ST"), (0,), (1,), (6,), (3,), link_delay=(3,)),
        (0,),
        (1,),
        4,
    )
    query = MaxScaleQuery("d")
    search = dict(up_to=F(3, 2))
    (ordinary,) = run_scale(
        query, p, **search, outputs=ng.Outputs(cost_distribution=True)
    )
    (delayed,) = run_scale(query, p, **search, outputs=BOTH)
    assert ordinary.scale == delayed.scale == F(3, 2)
    assert ordinary.history == delayed.history
    assert (
        ordinary.best.outputs.cost_distribution[0, 0].bins
        == (PathCostBin(3, 3, 6),)
        == delayed.best.outputs.cost_distribution[0, 0].bins
    )
    assert delayed.best.outputs.delay_distribution[0, 0].bins == _expected((3, 6))

    mixed = _prepare(
        Network(tuple("ABC"), (0, 0), (1, 2), (10, 10), (1, 11), link_delay=(1, 11)),
        (0,),
        (1, 2),
        10,
        ng.ForwardingModel(ng.ShortestPaths("equal")),
    )
    cases = (ng.Case(), ng.Case(prefix_metrics={1: 10}))
    messages = []
    for outputs in (ng.Outputs(cost_distribution=True), BOTH):
        with pytest.raises(ng.InputError) as found:
            run_scale(query, mixed, **search, cases=cases, outputs=outputs)
        messages.append(found.value.reason)
    assert (
        messages
        == [
            "case 1: demand 'd': shortest-path DAG does not give one actual cost per delivering source"
        ]
        * 2
    )


def test_documented_directional_link_delay():
    net = Network(tuple("ST"), (0,), (1,), (1,), (1,), link_delay=((F(5, 2), 7),))
    for src, dst, delay in ((0, 1, F(5, 2)), (1, 0, 7)):
        assert _bins(_prepare(net, (src,), (dst,), 1)) == [_expected((delay, 1))]


@pytest.mark.parametrize(
    "routing",
    [
        ng.ForwardingModel(ng.CentralizedTE("optimized")),
        ng.Mesh("m", 1, ng.DistributedTE()),
    ],
)
def test_virtual_egress_does_not_add_delay(routing):
    net = Network(
        tuple("ABCX"), (0, 3, 3), (3, 1, 2), (8, 10, 6), (1, 1, 2), link_delay=(1, 1, 2)
    )
    p = _prepare(net, (0,), (1, 2), 10, routing)
    cases = (ng.Case(last_resort=ng.Elements(nodes=(1,))),)
    assert _bins(p, cases) == [_expected((2, 2), (3, 6))]
    _agrees(p, cases)


def test_rule_a_ignores_a_carried_branch_that_never_reaches_delivery():
    # A and B have different delays to M. M sends through C and D, but
    # another leaf takes the only unit on C-T. The leaf delivers just
    # one unit from A over M-D-T, at 1 + 1 + 1.
    net = Network(
        tuple("ABMCDT"),
        (0, 1, 2, 2, 3, 4),
        (2, 2, 3, 4, 5, 5),
        (2, 2, 2, 2, 1, 1),
        (1,) * 6,
        link_delay=(1, 3, 1, 1, 5, 1),
    )
    policy = ng.ForwardingModel(ng.ShortestPaths("equal"), admission="none")
    other = Demand("a", 10, ng.Flow((3,), (5,)), forwarding=policy)
    leaf = Demand("d", 4, ng.Flow((0, 1), (5,)), forwarding=policy)
    p = ng_prepare(net, demands={"d": (other, leaf)}, units=UnitsSettings(1))
    result = _run(p, outputs=ng.Outputs(delay_distribution=True, edge_flows=True))
    assert tuple(row.demand for row in result.rows) == ("a", "d")
    assert result.outputs.edge_flows.links[0, 1, :, 0].tolist() == [2, 2, 2, 2, 0, 1]
    assert result.outputs.delay_distribution[0, 1].bins == _expected((3, 1))


def test_scale_without_delay_places_once_per_probe(monkeypatch):
    from ngraph.analysis import max_scale

    place = max_scale._place
    scales = []

    def observe(prepared, query, *args, **kwargs):
        scales.append(query.scale)
        return place(prepared, query, *args, **kwargs)

    monkeypatch.setattr(max_scale, "_place", observe)
    search = dict(up_to=4)
    (result,) = run_scale(MaxScaleQuery("d"), _trunk(), **search)
    assert result.best is not None
    assert scales == [probe.scale for probe in result.history]


def test_scale_delay_does_not_read_discarded_probes():
    query = MaxScaleQuery("d")
    p = _trunk()
    search = dict(resolution=1, up_to=4)
    (plain,) = run_scale(query, p, **search)
    (answer,) = run_scale(query, p, **search, outputs=DELAY)
    assert answer.history == plain.history
    assert [(probe.scale, probe.outcome) for probe in answer.history[:2]] == [
        (2, "infeasible"),
        (1, "feasible"),
    ]
    assert answer.scale == 1
    assert answer.best.outputs.delay_distribution[0, 0].bins == _expected(
        (3, 2), (6, 2)
    )


def test_scale_delay_refusal_names_the_returned_placements_case():
    p = _stages(5)
    cases = (ng.Case(links=(5,)), ng.Case())
    search = dict(resolution=1, up_to=1)
    with pytest.raises(ng.InputError) as found:
        run_scale(MaxScaleQuery("d"), p, cases=cases, outputs=DELAY, **search)
    assert found.value.reason.startswith("case 1: demand 'd': ambiguous: node 'M'")


def test_float_delay_column_publishes_exact_fractions():
    net = Network(
        tuple("SMT"), (0, 1), (1, 2), (10, 10), (1, 1), link_delay=np.array([0.1, 0.2])
    )
    ((value,),) = _bins(_prepare(net, (0,), (2,), 1))
    assert type(value.delay) is F
    assert value.delay == F(0.1) + F(0.2)
    assert value.delivered_units == 1


def _lossy_pinned():
    net = Network(
        tuple("SABT"),
        (0, 1, 0, 3, 0),
        (1, 3, 2, 2, 3),
        (10, 1, 10, 10, 10),
        (1,) * 5,
        link_delay=((1, 9), (2, 9), (3, 9), (9, 4), (10, 9)),
    )
    routing = ng.ForwardingModel(
        ng.PinnedRoutes(("a", "b", "c")),
        admission="none",
        routes={
            "a": ng.RouteSpec(nodes=(0, 1, 3)),
            "b": ng.RouteSpec(nodes=(0, 2, 3)),
            "c": ng.RouteSpec(nodes=(0, 3)),
        },
    )
    return _prepare(net, (0,), (3,), 6, routing)


def test_tunnel_bins_use_delivered_units_not_assigned_units():
    result = _run(
        _lossy_pinned(), outputs=ng.Outputs(delay_distribution=True, by_tunnel=True)
    )
    (a, b, c) = result.outputs.by_tunnel[0, 0]
    assert [(row.assigned, row.delivered) for row in (a, b, c)] == [
        (2, 1),
        (2, 2),
        (2, 2),
    ]
    assert result.delivered.tolist() == [[5]]
    assert result.outputs.delay_distribution[0, 0].bins == _expected(
        (3, 1), (7, 2), (10, 2)
    )


@pytest.mark.parametrize(
    ("fixture", "edge", "below", "at"),
    [(_lossy_pinned, 7, 1, 3), (_shared_link, 2, 0, 1), (_branch_loss, 8, 2, 3)],
    ids=("T", "A", "B"),
)
def test_bound_counts_on_and_just_below_a_bin_edge(
    fixture, edge, below, at, monkeypatch
):
    assert _read_bounds(fixture(), (F(edge) - F(1, 1000), edge), monkeypatch) == [
        below,
        at,
    ]


def test_side_check_requires_every_delivering_source_to_be_on_one_side(monkeypatch):
    # A has span 3..7, B has 5..9, E has only 20. A or B straddles the
    # tested bounds 3 and 8, even though E is entirely above both.
    p = _prepare(
        Network(
            tuple("ABMCDTE"),
            (0, 1, 2, 2, 3, 4, 6),
            (2, 2, 3, 4, 5, 5, 5),
            (10,) * 7,
            (1,) * 7,
            link_delay=(1, 3, 1, 2, 1, 4, 20),
        ),
        (0, 1, 6),
        (5,),
        6,
    )
    low, at_first, before_last, at_last, between, all_within = _read_bounds(
        p, (2, 3, 8, 9, 19, 20), monkeypatch
    )
    assert (low, at_last, between, all_within) == (0, 4, 4, 6)
    for reading, expected in ((at_first, (0, 2)), (before_last, (2, 4))):
        assert isinstance(reading, delays._DelayRange)
        assert (reading.lower, reading.upper) == expected
        assert reading.detail.startswith("node 'M'")


def test_a_continuation_that_stops_again_is_not_a_witness():
    # At M the fast class has three units and the slow class one.
    # Of the two extrema, one sends mixed classes to D's lossy link.
    p = _prepare(
        Network(
            tuple("SABMCDT"),
            (0, 0, 1, 2, 3, 3, 4, 5),
            (1, 2, 3, 3, 4, 5, 6, 6),
            (3, 1, 10, 10, 1, 3, 10, 2),
            (1,) * 8,
            link_delay=(1, 4, 0, 0, 2, 6, 0, 0),
        ),
        (0,),
        (6,),
        4,
        ng.ForwardingModel(ng.ShortestPaths("weighted"), admission="none"),
    )
    final = _run(p, outputs=ng.Outputs(edge_flows=True))
    assert final.outputs.edge_flows.links[0, 0, :, 0].tolist() == [
        3,
        1,
        3,
        1,
        1,
        3,
        1,
        2,
    ]
    with pytest.raises(ng.InputError) as found:
        _run(p)
    assert found.value.reason.startswith(
        "case 0: demand 'd': not-covered: node 'M' holds [3 at delay 1, 1 at delay 4]"
    )
    assert "both fit" not in found.value.reason


@pytest.mark.parametrize(
    ("arcs", "admitted", "delivered", "source_rows", "reason"),
    [
        (((0, 2, 2), (2, 3, 1)), 2, 1, True, "a destination forwards carried units"),
        (((0, 1, 2), (1, 0, 1), (1, 2, 1)), 1, 1, True, "carried links form a cycle"),
        (
            ((0, 3, 2), (1, 2, 1)),
            2,
            1,
            True,
            "a delivering source has no carried path to delivery",
        ),
        (
            ((0, 1, 2), (0, 2, 1), (1, 2, 2)),
            2,
            2,
            True,
            "carried units do not account for final delivery",
        ),
        (
            ((0, 2, 1),),
            1,
            1,
            False,
            "final source delivery or directed link loads are missing",
        ),
    ],
    ids=(
        "forwarding-destination",
        "cycle",
        "no-path",
        "inconsistent-totals",
        "missing-source",
    ),
)
def test_carried_graph_refusals(arcs, admitted, delivered, source_rows, reason):
    # Exercise the projection boundary directly. Equal shortest paths on a
    # valid case do not normally produce these final-record shapes.
    starts, ends, carried = zip(*arcs, strict=True)
    links = len(arcs)
    p = _prepare(
        Network(
            tuple("SMTZ"),
            starts,
            ends,
            (10,) * links,
            (1,) * links,
            link_delay=(1,) * links,
        ),
        (0,),
        (2,),
        admitted,
    )
    roster = p.rosters["d"]
    topology = roster._topology
    (demand,) = roster._demands
    result = SimpleNamespace(
        delivered=delivered,
        by_tunnel=(),
        by_source=(
            SimpleNamespace(
                source=topology.node_id_by_name["S"],
                admitted=admitted,
                delivered=delivered,
            ),
        )
        if source_rows
        else None,
        edge_flows=tuple(
            (int(edge), units)
            for edge, units in zip(topology.link_edges[:, 0], carried, strict=True)
        ),
    )
    draw = SimpleNamespace(delivery=result, demand=demand)
    assert delays._project_delay(
        topology, p.network.link_delay, draw
    ) == delays._DelayRefusal(
        "not-covered",
        reason,
    )
