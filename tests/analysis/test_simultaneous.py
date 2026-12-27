"""Full-offer delivery shares within the priority selected by the network."""

from dataclasses import replace
from itertools import permutations

import netgraph_core as core
import pytest

import ngraph as ng
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand, Split, Unplaced
from tests.analysis.test_failure_states import ROUND_LIMIT, not_settled, physical
from tests.controller.helpers import physical_case
from tests.prepared import prepare, run_scale
from tests.prepared import prepare as ng_prepare


def test_interaction_is_not_a_query_argument():
    assert PlacementQuery("d").demands == "d"
    for old in ("ordered", "simultaneous", "parallel"):
        with pytest.raises(
            TypeError, match="unexpected keyword argument 'interaction'"
        ):
            PlacementQuery("d", interaction=old)


def test_one_list_shares_losses_where_the_ordered_list_gives_priority():
    model = ng.ForwardingModel(ng.ShortestPaths(), admission="none")
    net = Network(("S", "T"), (0,), (1,), (10,), (1,))
    for priorities, expected in (((0, 0), [5, 5]), ((0, 1), [10, 0])):
        demands = tuple(
            Demand(name, 10, ng.Flow((0,), (1,)), model, priority)
            for name, priority in zip("ab", priorities, strict=True)
        )
        prep = ng_prepare(net, demands={"d": demands}, units=UnitsSettings(1))
        value = PlacementQuery("d").run(prep, outputs=ng.Outputs(forwarding=True))
        assert value.requested.tolist() == [[10, 10]]
        assert value.delivered.tolist() == [expected]
        replayed = value.outputs.forwarding[0]._run()
        assert replayed.delivered.tolist() == [expected]
        assert replayed.edge_drops.tolist() == [[10 - units for units in expected]]


def test_permuting_declarations_does_not_change_the_labelled_integer_shares():
    model = ng.ForwardingModel(ng.ShortestPaths(), admission="none")
    net = Network(("S", "T"), (0,), (1,), (2,), (1,))
    for names in permutations("abc"):
        rows = [Demand(name, 2, ng.Flow((0,), (1,)), model) for name in names]
        p = ng_prepare(net, units=UnitsSettings(1), demands={"d": rows})
        r = PlacementQuery("d").run(p, outputs=ng.Outputs(forwarding=True))
        expected = {"a": 1, "b": 1, "c": 0}
        assert dict(zip(names, r.delivered[0], strict=True)) == expected
        assert (
            dict(zip(names, r.outputs.forwarding[0]._run().delivered[0], strict=True))
            == expected
        )


def ring(z_volume):
    links = (
        ("P", "Q", 1, 1),
        ("Q", "R", 10, 1),
        ("R", "S", 2, 1),
        ("S", "P", 10, 1),
        ("W", "P", 9, 1),
    )
    net = physical(links)
    ids = {x: i for i, x in enumerate(net.node_names)}
    paths = (
        ("a", ("P", "Q", "R", "S"), 1),
        ("b", ("R", "S", "P", "Q"), 2),
        ("z", ("W", "P", "Q"), z_volume),
    )
    demands = tuple(
        Demand(
            name,
            rate,
            ng.Flow((ids[path[0]],), (ids[path[-1]],)),
            ng.ForwardingModel(
                ng.PinnedRoutes((name,)),
                admission="none",
                routes={name: ng.RouteSpec(nodes=tuple(ids[node] for node in path))},
            ),
        )
        for name, path, rate in paths
    )
    return ng_prepare(net, demands={"d": demands}, units=UnitsSettings(1))


def test_a_simultaneous_cycle_is_that_case_and_states_outcome():
    p = ring(2)
    cut = physical_case(p, links=("W|P|0",))
    q = PlacementQuery("d")
    a = q.run(p, cases=(ng.Case(), cut), outputs=ng.Outputs(forwarding=True))
    assert a.delivered[0].tolist() == [0, 1, 0]
    assert a.failures == {1: not_settled("0 from P, 2 from R")}
    assert a.outputs.forwarding[1] == ng.Unavailable("failed")
    replayed = a.outputs.forwarding[0]._run(cases=(cut,))
    assert replayed.failures == {0: not_settled("0 from P, 2 from R")}


def test_a_simultaneous_baseline_outcome_with_converged_only():
    p = ring(1)
    cut = physical_case(p, links=("P|Q|0",))
    result = PlacementQuery("d").run(
        p, cases=(ng.Case(), cut), outputs=ng.Outputs(forwarding=True)
    )
    assert result.failures == {0: not_settled("0 from P, 2 from R")}
    assert result.outputs.forwarding[0] == ng.Unavailable("failed")
    assert result.delivered[1].tolist() == [0, 0, 0]
    assert result.source_drops[1].tolist() == [1, 2, 1]


def pool_prepared(volume, queries, combine=False, units=None, *, admission="none"):
    """Three sources, with one pool per leaf or a single combined pool."""
    net = Network(
        ("S0", "S1", "S2", "T")
        if combine
        else ("S0", "S1", "S2", "T", "X0", "X1", "X2"),
        (0, 1, 2),
        (3, 3, 3),
        (200, 200, 200),
        (1, 1, 1),
    )
    flows = (
        ng.Flow((0, 1, 2), (3,))
        if combine
        else Split(
            tuple(ng.Flow((i, i + 4), (3,)) for i in range(3)),
        )
    )
    traffic = Demand(
        "pooled",
        volume,
        flows,
        ng.Mesh(
            "te-16",
            16,
            ng.CentralizedTE("optimized", prefer_headroom=True),
            admission=admission,
        ),
    )
    return ng_prepare(
        net,
        demands={"d": (traffic,)},
        queries=queries,
        units=units or UnitsSettings(1),
    )


def test_planned_and_unplanned_calls_rescale_the_original_tree():
    query = PlacementQuery("d")
    prep = pool_prepared(1, (query,))
    assert query.run(prep).delivered.tolist() == [[1, 0, 0]]
    for have_plan in (False, True):
        for factor, expected in ((0.5, (2, 2, 1)), (1, (4, 3, 3)), (2, (7, 7, 6))):
            question = PlacementQuery("d", scale=factor)
            prep = pool_prepared(10, (question,) if have_plan else ())
            result = question.run(prep)
            assert tuple(result.delivered[0]) == expected
            assert not result.edge_drops.any()


def test_max_scale_uncontrolled_without_a_pool():
    net = Network(("S", "T", "U"), (0, 2), (1, 1), (100, 100), (1, 1))
    plain = Demand(
        "plain", 10, ng.Flow((0,), (1,)), ng.ForwardingModel(ng.ShortestPaths())
    )
    dead_pool = Demand(
        "pooled",
        10,
        Unplaced("empty_selection"),
        ng.Mesh("te-16", 16, ng.CentralizedTE("optimized")),
    )
    search = MaxScaleQuery("d")
    value = ng_prepare(
        net,
        demands={"d": (plain, dead_pool)},
        queries=(search,),
        units=UnitsSettings(1),
    )
    alpha = run_scale(search, value)[0].scale
    next_p = prepare(
        value.network,
        units=UnitsSettings(value.q),
        demands={
            "next": (
                replace(plain, forwarding=replace(plain.forwarding, admission="none")),
                dead_pool,
            )
        },
    )
    result = PlacementQuery("next", alpha).run(next_p)
    assert [row.demand for row in result.rows] == ["plain"]
    assert result.admission == ("none",)
    assert result.ingress == ()


def test_lossy_ingress_counts_in_the_range_check():
    volume = float(2**61)
    auto = UnitsSettings("auto")
    planned = (PlacementQuery("d"),)
    plain = pool_prepared(volume, planned, True, auto, admission="controlled")
    lossy = pool_prepared(volume, planned, True, auto)
    assert lossy._topology.q > plain._topology.q
    assert sum(map(int, lossy._topology.graph.edge_capacity_units())) < 2**62
    assert lossy.units_report.range_limit.kind == "capacity_sum"


def test_automatic_resolution_passes_a_q_whose_budget_does_not_fit():
    args = (1, (PlacementQuery("d", float(2**62)),), True)
    for prep in (
        pool_prepared(*args, UnitsSettings(4)),
        pool_prepared(*args, UnitsSettings("auto")),
    ):
        assert prep._topology.q == 4
        assert prep.units_report.augmented_capacity_sum_units == 3 * 2**60 + 300


def test_the_range_check_counts_only_what_a_budget_adds():
    net = physical(
        [(f"S{i}", "T", 200, 1) for i in range(3)]
        + [(f"S{i}", f"X{i}", 1.0e17, 1) for i in range(3)]
    )
    indices = {name: index for index, name in enumerate(net.node_names)}
    chosen = []
    for admission in ("controlled", "none"):
        spec = Demand(
            "pooled",
            9.0e16,
            ng.Flow(tuple(indices[f"S{i}"] for i in range(3)), (indices["T"],)),
            ng.Mesh(
                "te-16",
                16,
                ng.CentralizedTE("optimized", prefer_headroom=True),
                admission=admission,
            ),
        )
        value = ng_prepare(net, demands={"d": (spec,)}, queries=(PlacementQuery("d"),))
        chosen.append(value._topology.q)
    assert chosen == [0.25, 0.25]


@pytest.mark.parametrize("failure_point", [0, 1, 2, 3])
def test_imports_are_released_when_a_list_fails_and_a_retry_matches(
    monkeypatch, failure_point
):
    p = ring(2)
    query = PlacementQuery("d")
    outputs = ng.Outputs(edge_flows=True, drops_by_edge=True)
    from tests.result_values import snapshot

    def go():
        return query.run(p, outputs=outputs, workers=1)

    def signature(analysis):
        return snapshot(
            (
                analysis.delivered,
                analysis.admitted,
                analysis.source_drops,
                analysis.edge_drops,
                analysis.outputs.edge_flows.links,
                analysis.outputs.drops_by_edge.tolist(),
            )
        )

    expected = signature(go())
    owners = []
    calls = []
    real_owner = core.FlowPolicy

    def observe(*args, **kwargs):
        owner = real_owner(*args, **kwargs)
        owners.append(owner)

        class Participant:
            config = owner.config
            remove = owner.remove

            def evaluate(self, *args, **kwargs):
                index = len(calls)
                calls.append(index)
                if index == failure_point:
                    raise MemoryError("setup")
                return owner.evaluate(*args, **kwargs)

        return Participant()

    def fail(*args, **kwargs):
        raise MemoryError("joint delivery")

    with monkeypatch.context() as patch:
        patch.setattr(core, "FlowPolicy", observe)
        if failure_point == 3:
            patch.setattr(core, "replay_forwarding", fail)
        with pytest.raises(MemoryError, match="setup|joint delivery"):
            go()
    assert len(owners) == 3
    assert all(owner.program is None and not owner.records() for owner in owners)
    assert calls == list(range(min(failure_point + 1, 3)))
    assert signature(go()) == expected


def test_a_loss_iteration_outcome_belongs_to_its_case_and_state(monkeypatch):
    p = ring(2)
    q = PlacementQuery("d")
    f = q.run(p, outputs=ng.Outputs(forwarding=True)).outputs.forwarding[0]
    real = core.replay_forwarding
    calls = []

    def fail_second(*args, **kwargs):
        calls.append(True)
        if len(calls) == 2:
            error = core.ForwardingConvergenceError(ROUND_LIMIT)
            error.edges = (0,)
            error.reason = "round-limit"
            raise error
        return real(*args, **kwargs)

    cases = (ng.Case(), ng.Case(), ng.Case())
    with monkeypatch.context() as patch:
        patch.setattr(core, "replay_forwarding", fail_second)
        result = f._run(cases=cases, workers=1)
    assert result.failures == {1: not_settled("0 from P", 64)}
    assert result.failed.tolist() == [False, True, False]
    assert result.delivered[0].tolist() == result.delivered[2].tolist() == [0, 1, 0]


def test_without_a_pool_the_range_screen_needs_no_outgoing_pass(monkeypatch):
    import ngraph.analysis.preparation as planning

    scans = []
    original = planning._outgoing
    monkeypatch.setattr(
        planning, "_outgoing", lambda net, q: scans.append(q) or original(net, q)
    )
    ng_prepare(physical((("S", "T", 10, 1),)))
    assert not scans
    pool_prepared(10, (PlacementQuery("d"),), True)
    assert scans


@pytest.mark.parametrize(
    ("routing", "held"),
    [(ng.DistributedTE(), 6), (ng.CentralizedTE("equal"), 0)],
)
def test_explicitly_uncontrolled_tunnel_setup_keeps_its_holds(routing, held):
    net = physical(
        (("S", "A", 10, 1), ("A", "T", 10, 1), ("S", "B", 10, 2), ("B", "T", 10, 2))
    )
    index = {name: i for i, name in enumerate(net.node_names)}
    flow = ng.Flow((index["S"],), (index["T"],))
    demands = (
        Demand("d1", 12, flow, ng.Mesh("m", 2, routing, admission="none")),
        Demand(
            "d2", 10, flow, ng.ForwardingModel(ng.ShortestPaths(), admission="none")
        ),
    )
    prep = ng_prepare(net, demands={"d": demands}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(
        prep, outputs=ng.Outputs(edge_reservations=True, plan=True)
    )
    assert result.delivered.tolist() == [[10, 6]]
    (pair,) = result.outputs.plan[0, 0].pairs
    assert (pair.bandwidth, pair.tunnel_count, pair.tunnels_up) == (12, 2, 2)
    from tests.prepared import direction_name

    holds = result.outputs.edge_reservations.links[0, 0]
    for i, ends in enumerate(zip(net.link_source, net.link_target, strict=True)):
        for side, node in enumerate(ends):
            direction = direction_name(net, ng.DirectedLink(i, int(node)))
            assert int(holds[i, side]) == (held if direction == "forward" else 0)


def _permutation_fixture(kind):
    if kind == "available":
        net = Network(("S", "T"), (0, 0), (1, 1), (10, 10), (1, 1))
        flow = ng.Flow((0,), (1,))
        fwd = ng.ForwardingModel(
            ng.ShortestPaths(multipath=False, tie_break="higher_available_capacity"),
            admission="none",
        )
        return net, tuple(Demand(name, 10, flow, fwd) for name in "ab"), ng.Case()

    links = (
        (("S", "T", 10, 1),)
        if kind == "pinned and T1"
        else (
            ("S", "A", 10, 1),
            ("A", "T", 10, 1),
            ("S", "B", 10, 2),
            ("B", "T", 10, 2),
        )
    )
    net = physical(links)
    ids = {x: i for i, x in enumerate(net.node_names)}
    flow = ng.Flow((ids["S"],), (ids["T"],))
    route = tuple(ids[node] for node in ("S", "T") if node in ids)
    if kind != "pinned and T1":
        route = tuple(ids[node] for node in ("S", "B", "T"))
    admission = "controlled" if kind == "controller and pinned ECMP" else "none"
    pinned = ng.ForwardingModel(
        ng.PinnedRoutes(("p",)),
        admission=admission,
        routes={"p": ng.RouteSpec(nodes=route)},
    )
    te = (
        ng.Mesh("te", 1, ng.DistributedTE(), admission=admission)
        if kind == "pinned and T1"
        else ng.Mesh("te", 2, ng.DistributedTE(), admission=admission)
        if kind == "T1 and pinned ECMP"
        else ng.ForwardingModel(ng.CentralizedTE("optimized"))
    )
    items = [
        Demand("pin", 10 if kind == "pinned and T1" else 4, flow, pinned),
        Demand("te", 10 if kind == "pinned and T1" else 12, flow, te),
    ]
    if kind != "pinned and T1":
        items.append(
            Demand(
                "ecmp",
                10,
                flow,
                ng.ForwardingModel(ng.ShortestPaths(), admission=admission),
            )
        )
    prep = ng_prepare(net, demands={"d": tuple(items)}, units=UnitsSettings(1))
    return (
        net,
        tuple(items),
        (
            ng.Case()
            if kind != "T1 and pinned ECMP"
            else physical_case(prep, links=("A|T|0",))
        ),
    )


@pytest.mark.parametrize(
    "kind",
    ["available", "pinned and T1", "T1 and pinned ECMP", "controller and pinned ECMP"],
)
def test_permuting_the_submitted_participants_changes_nothing(kind, monkeypatch):
    net, rows, cut = _permutation_fixture(kind)
    prepared = ng_prepare(net, demands={"d": rows}, units=UnitsSettings(1))
    query = PlacementQuery("d")
    opts = ng.Outputs(forwarding=True, edge_flows=True, loads=True, drops_by_edge=True)
    from tests.result_values import snapshot

    def go():
        value = query.run(prepared, cases=(ng.Case(), cut), outputs=opts, workers=1)
        installed = value.outputs.forwarding[0]._run(
            cases=(cut,), outputs=replace(opts, forwarding=False), workers=1
        )
        return value, installed

    def readings(result):
        return snapshot(
            (
                result.delivered,
                result.admitted,
                result.source_drops,
                result.edge_drops,
                result.outputs.edge_flows.links,
                result.outputs.drops_by_edge.tolist(),
            )
        )

    baseline = go()
    expected = tuple(map(readings, baseline))
    if kind == "available":
        assert baseline[0].delivered.tolist() == [[5, 5], [5, 5]]
        assert baseline[0].outputs.loads[0].tolist() == [[10, 0], [0, 0]]
        assert baseline[0].outputs.edge_flows.links[0].tolist() == [
            [[5, 0], [0, 0]],
            [[5, 0], [0, 0]],
        ]
    place = core.place_priority
    replay = core.replay_forwarding
    for order in permutations(range(len(rows))):

        def permute_replay(graph, replays, order=order, **kwargs):
            if isinstance(replays, core.PriorityPlacement):
                return replay(graph, replays, **kwargs)
            result = replay(graph, tuple(replays[j] for j in order), **kwargs)
            return tuple(result[order.index(j)] for j in range(len(order)))

        def permute_place(graph, claims, order=order, **kwargs):
            rank = tuple(claims)
            return place(
                graph,
                {rank[i]: claims[rank[i]] for i in order if i < len(rank)},
                **kwargs,
            )

        with monkeypatch.context() as patch:
            patch.setattr(core, "place_priority", permute_place)
            patch.setattr(core, "replay_forwarding", permute_replay)
            assert tuple(map(readings, go())) == expected, (kind, order)
