"""Exact native delivery controls across detected and invisible failures."""

from dataclasses import replace

import pytest

import ngraph as ng
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.prepared import prepare
from tests.prepared import prepare as ng_prepare


def _run(names, links, demands, case, *, repair=False, switch=False):
    net = Network(
        names,
        tuple(a for a, _, _ in links),
        tuple(b for _, b, _ in links),
        tuple(cap for _, _, cap in links),
        (1,) * len(links),
        node_local_repair=(repair,) * len(names),
        node_switchover=(switch,) * len(names),
    )
    p = ng_prepare(net, demands={"d": demands}, units=UnitsSettings(1))
    query = PlacementQuery("d")
    flags = ng.Outputs(loads=True, drops_by_edge=True, forwarding=True)
    source = query.run(p, outputs=flags)
    installed = source.outputs.forwarding[0]
    computed = query.run(p, cases=(case,), outputs=ng.Outputs(loads=True))
    delivered = installed._run(cases=(case,), outputs=replace(flags, forwarding=False))
    return source, computed, delivered


def _demand(source, target, amount, *, name="d", model=None, priority=0):
    return Demand(
        name,
        amount,
        ng.Flow((source,), (target,)),
        model or ng.ForwardingModel(ng.ShortestPaths(), admission="none"),
        priority,
    )


@pytest.mark.parametrize(
    "down,drop,expected",
    [
        ((0, 2), (), (6, 2, 6)),
        ((0,), (2,), (3, 2, 3)),
        ((), (0, 2), (2, 2, 2)),
    ],
)
def test_three_link_failures_keep_a_drop_in_the_installed_group(down, drop, expected):
    demand = _demand(0, 1, 6)
    delivery = ng.Case(links=down, capacities=dict.fromkeys(drop, 0))
    plan = ng.Case(links=down)
    code = (("A", "B"), ((0, 1, 2), (0, 1, 10), (0, 1, 6)), (demand,))
    _, _, kept = _run(*code, delivery)
    _, _, repaired = _run(*code, delivery, repair=True)
    source, _, _ = _run(*code, plan)
    # Compute on the plan case, then deliver that installation if anything
    # drops without a routing notification.
    n = source._prepared
    opts = ng.Outputs(forwarding=bool(drop))
    computed = PlacementQuery("d").run(n, cases=(plan,), outputs=opts)
    if drop:
        computed = computed.outputs.forwarding[0]._run(cases=(delivery,))
    assert (
        computed.delivered[0, 0],
        kept.delivered[0, 0],
        repaired.delivered[0, 0],
    ) == expected
    assert kept.requested.tolist() == [[6]]


def test_diamond_and_uninstalled_backup():
    links = ((0, 1, 10), (1, 3, 10), (0, 2, 10), (2, 3, 10))
    names = ("A", "B", "C", "D")
    demand = _demand(0, 3, 10)
    down = ng.Case(links=(1,))
    for repair in (False, True):
        normal, computed, kept = _run(names, links, (demand,), down, repair=repair)
        assert normal.delivered.tolist() == [[10]]
        assert computed.delivered.tolist() == [[10]]
        assert kept.delivered.tolist() == [[5]]
        assert kept.outputs.drops_by_edge[0, 0] == (
            ng.EdgeAmount(ng.DirectedLink(1, 1), 5),
        )
    drop = normal.outputs.forwarding[0]._run(cases=(ng.Case(capacities={1: 0}),))
    assert drop.delivered.tolist() == [[5]]
    _, computed, kept = _run(
        ("A", "B", "C"),
        ((0, 1, 10), (0, 2, 10), (2, 1, 10)),
        (_demand(0, 1, 10),),
        ng.Case(links=(0,)),
        repair=True,
    )
    assert computed.delivered.tolist() == [[10]]
    assert kept.delivered.tolist() == [[0]]


@pytest.mark.parametrize(
    "repair,expected_loads,expected_delivered",
    [
        (False, [[0, 0], [0, 2], [3, 2], [3, 2]], [3, 2]),
        (True, [[0, 0], [0, 2], [6, 2], [6, 2]], [6, 2]),
    ],
)
def test_fabric_cut_preserves_the_surviving_direction_and_its_sender(
    repair, expected_loads, expected_delivered
):
    # The links are written in the sender order R0, P0, R0, P1.
    controlled = ng.ForwardingModel(ng.ShortestPaths())
    normal, computed, kept = _run(
        ("R0", "R1", "P0", "P1"),
        ((0, 2, 10), (2, 1, 10), (0, 3, 10), (3, 1, 10)),
        (
            _demand(0, 1, 6, name="east", model=controlled),
            _demand(1, 0, 4, name="west", model=controlled),
        ),
        ng.Case(links=(0,)),
        repair=repair,
    )
    assert normal.outputs.loads.tolist() == [[[3, 2], [3, 2], [3, 2], [3, 2]]]
    assert computed.outputs.loads.tolist() == [[[0, 0], [0, 0], [6, 4], [6, 4]]]
    assert computed.delivered.tolist() == [[6, 4]]
    assert kept.outputs.loads.tolist() == [expected_loads]
    assert kept.delivered.tolist() == [expected_delivered]


def test_bundled_circuit_loss_changes_capacity_without_device_reaction():
    _, computed, kept = _run(
        ("A", "B"),
        ((0, 1, 14),),
        (_demand(0, 1, 8, model=ng.ForwardingModel(ng.ShortestPaths())),),
        ng.Case(capacities={0: 7}),
        repair=True,
    )
    assert computed.admitted.tolist() == [[7]]
    assert kept.requested.tolist() == [[8]]
    assert kept.delivered.tolist() == [[7]]
    assert kept.outputs.drops_by_edge[0, 0] == (
        ng.EdgeAmount(ng.DirectedLink(0, 0), 1),
    )


@pytest.mark.parametrize("read_holds", [False, True])
def test_later_priority_retains_the_earlier_lsp_hold_not_just_its_traffic(
    monkeypatch, read_holds
):
    import netgraph_core as core

    net = Network(("A", "B", "C"), (0, 1), (1, 2), (10, 10), (1, 1))
    t1 = ng.Mesh("first", 1, ng.DistributedTE(), admission="none")
    later = ng.Mesh("second", 1, ng.DistributedTE())
    p = ng_prepare(
        net,
        units=UnitsSettings(1),
        demands={
            "d": (
                _demand(0, 2, 10, name="a", model=t1),
                _demand(0, 1, 10, name="b"),
                _demand(1, 2, 5, name="c", model=later, priority=1),
            )
        },
    )
    snapshots, ledger_reads = [], []
    native_outputs, reserved = core.OutputOptions, core.FlowLedger.reserved

    def request_outputs(**kwargs):
        if "edge_reservations" in kwargs:
            snapshots.append(kwargs["edge_reservations"])
        return native_outputs(**kwargs)

    def read_reserved(ledger):
        ledger_reads.append(1)
        return reserved(ledger)

    monkeypatch.setattr(core, "OutputOptions", request_outputs)
    monkeypatch.setattr(core.FlowLedger, "reserved", read_reserved)
    result = PlacementQuery("d").run(
        p, outputs=ng.Outputs(loads=True, edge_reservations=read_holds), workers=1
    )
    assert result.delivered.tolist() == [[5, 5, 0]]
    assert result.outputs.loads.tolist() == [[[10, 0], [5, 0]]]
    if read_holds:
        assert result.outputs.edge_reservations.links[0, 0].tolist() == [
            [10, 0],
            [10, 0],
        ]
    else:
        assert result.outputs.edge_reservations is None
    assert snapshots == [read_holds, read_holds]
    assert len(ledger_reads) == 1


@pytest.mark.parametrize("route,lower", [(("A", "B", "D"), 0), (("A", "C", "D"), 6)])
def test_later_priority_depends_on_the_installed_earlier_route(route, lower):
    net = Network(("A", "B", "C", "D"), (0, 1, 0, 2), (1, 3, 2, 3), (6,) * 4, (1,) * 4)
    node = {name: i for i, name in enumerate(net.node_names)}
    earlier = ng.ForwardingModel(
        ng.PinnedRoutes(("path",)),
        routes={"path": ng.RouteSpec(nodes=tuple(node[name] for name in route))},
    )
    later = ng.ForwardingModel(ng.ShortestPaths())
    p = ng_prepare(
        net,
        demands={
            "d": (
                _demand(0, 3, 6, name="a", model=earlier),
                _demand(1, 3, 6, name="b", model=later, priority=1),
            )
        },
        units=UnitsSettings(1),
    )
    result = PlacementQuery("d").run(p)
    assert result.delivered.tolist() == [[6, lower]]


def test_fair_bound_takes_a_group_sum_above_the_native_offer_limit():
    net = Network(("A", "B"), (0,), (1,), (2,), (1,))
    f = ng.ForwardingModel(ng.ShortestPaths())
    amount = 2**61
    p = ng_prepare(
        net,
        demands={
            "d": tuple(_demand(0, 1, amount, name=label, model=f) for label in "abc")
        },
        units=UnitsSettings(1),
    )
    r = PlacementQuery("d").run(p)
    assert tuple(map(int, r.requested[0])) == (amount,) * 3
    assert r.delivered.tolist() == [[1, 1, 0]]


@pytest.mark.parametrize("cut, expected", [(10, [5, 5, 5]), (9, [5, 4, 5])])
def test_overlapping_endpoint_limits_use_a_labelled_certificate(cut, expected):
    # A's two requests share a cut of cut units. The two requests to T
    # share a second cut of the same size. Each request is ten.
    net = Network(
        ("A", "B", "X", "Y", "T", "U"),
        (0, 2, 1, 2, 3),
        (2, 5, 3, 3, 4),
        (cut, 20, 10, 20, cut),
        (1,) * 5,
    )
    fwd = ng.ForwardingModel(ng.ShortestPaths())
    p = ng_prepare(
        net,
        demands={
            "d": (
                _demand(0, 5, 10, name="a", model=fwd),
                _demand(0, 4, 10, name="b", model=fwd),
                _demand(1, 4, 10, name="c", model=fwd),
            )
        },
        units=UnitsSettings(1),
    )
    result = PlacementQuery("d").run(p)
    assert result.delivered.tolist() == [expected]


@pytest.mark.parametrize("both,expected", [(False, (16, 8, 10)), (True, (10, 0, 0))])
def test_two_installed_lsp_branches_and_a_longer_detour(both, expected):
    names = ("A", "B", "C", "T", "D")
    links = ((0, 1, 10), (1, 3, 10), (0, 2, 10), (2, 3, 10), (1, 4, 10), (4, 3, 10))
    mesh = ng.Mesh("m", 2, ng.CentralizedTE("optimized"))
    demand = _demand(0, 3, 16, model=mesh)
    case = ng.Case(links=(1, 3) if both else (1,))
    _, computed, kept = _run(names, links, (demand,), case)
    _, _, switched = _run(names, links, (demand,), case, switch=True)
    assert (
        computed.delivered[0, 0],
        kept.delivered[0, 0],
        switched.delivered[0, 0],
    ) == expected
    if both:
        assert switched.source_drops.tolist() == [[16]]
        assert switched.edge_drops.tolist() == [[0]]
    else:
        assert switched.source_drops.tolist() == [[0]]
        assert switched.outputs.drops_by_edge[0, 0] == (
            ng.EdgeAmount(ng.DirectedLink(2, 0), 6),
        )


@pytest.mark.parametrize(
    "local,amount",
    [
        ((False, False, False, False, False, False), 4),
        ((False, True, False, False, False, False), 6),
        ((True, True, True, True, True, True), 8),
    ],
)
def test_reaction_is_local_to_the_owner_of_a_down_member(local, amount):
    net = Network(
        ("A", "B", "C", "D", "E", "T"),
        (0, 0, 1, 1, 2, 2, 3, 4),
        (1, 2, 3, 4, 3, 4, 5, 5),
        (10,) * 8,
        (1,) * 8,
        node_local_repair=local,
    )
    p = ng_prepare(net, demands={"d": (_demand(0, 5, 8),)}, units=UnitsSettings(1))
    q = PlacementQuery("d")
    a = q.run(p, outputs=ng.Outputs(forwarding=True))
    cases = (ng.Case(nodes=(3,)),)
    assert a.outputs.forwarding[0]._run(cases=cases).delivered.tolist() == [[amount]]
    assert q.run(p, cases=cases).delivered.tolist() == [[8]]


@pytest.mark.parametrize("priorities,expected", [((0, 0), [7, 7]), ((0, 1), [10, 4])])
def test_controller_rows_share_one_service_cut_by_priority(priorities, expected):
    net = Network(("A", "B"), (0,), (1,), (14,), (1,))
    f = ng.ForwardingModel(ng.CentralizedTE("optimized"))
    p = ng_prepare(
        net,
        demands={
            "d": (
                _demand(0, 1, 10, name="a", model=f, priority=priorities[0]),
                _demand(0, 1, 10, name="b", model=f, priority=priorities[1]),
            )
        },
        units=UnitsSettings(1),
    )
    result = PlacementQuery("d").run(p, outputs=ng.Outputs(loads=True))
    assert result.delivered.tolist() == [expected]
    assert result.outputs.loads.tolist() == [[[14, 0]]]


def test_capacity_zero_blackholes_an_lsp_without_switchover():
    net = Network(
        ("A", "B", "T"),
        (0, 1),
        (1, 2),
        (10, 10),
        (1, 1),
        node_switchover=(True, False, False),
    )
    mesh = ng.Mesh("m", 1, ng.CentralizedTE("optimized"))
    p = ng_prepare(
        net, demands={"d": (_demand(0, 2, 8, model=mesh),)}, units=UnitsSettings(1)
    )
    a = PlacementQuery("d").run(p, outputs=ng.Outputs(forwarding=True))
    kept = a.outputs.forwarding[0]._run(
        cases=(ng.Case(capacities={ng.DirectedLink(1, 1): 0}),),
        outputs=ng.Outputs(by_tunnel=True, loads=True),
    )
    assert kept.delivered.tolist() == [[0]]
    assert kept.outputs.loads.tolist() == [[[8, 0], [0, 0]]]
    assert kept.source_drops.tolist() == [[0]]
    assert kept.edge_drops.tolist() == [[8]]
    (flow,) = kept.outputs.by_tunnel[0, 0]
    assert (flow.status, flow.assigned, flow.total_edge_drops) == ("blackholed", 8, 8)


def test_coarse_sixteen_lsp_chain_does_not_certify_the_zero_setup():
    net = Network(("A", "B", "T"), (0, 1), (1, 2), (10, 10), (1, 1))
    first = ng.Mesh("a", 16, ng.CentralizedTE("optimized"))
    second = ng.Mesh("b", 16, ng.CentralizedTE("optimized"))
    p = ng_prepare(
        net,
        demands={
            "d": (
                _demand(0, 2, 8, name="a", model=first),
                _demand(1, 2, 8, name="b", model=second),
            )
        },
        units=UnitsSettings(1),
    )
    result = PlacementQuery("d").run(p, outputs=ng.Outputs(plan=True, forwarding=True))
    assert result.delivered.tolist() == [[0, 0]]
    assert all(plan.insufficient_resolution for plan in result.outputs.plan[0])
    assert all(not program.tunnels for program in result.outputs.forwarding[0].programs)


def test_two_rounded_splits_use_a_whole_unit_feasible_program():
    net = Network(("A", "T"), (0, 0), (1, 1), (10, 2), (1, 1))
    f = ng.ForwardingModel(ng.ShortestPaths())
    p = ng_prepare(
        net,
        demands={
            "d": (
                _demand(0, 1, 4, name="a", model=f),
                _demand(0, 1, 4, name="b", model=f),
            )
        },
        units=UnitsSettings(1),
    )
    result = PlacementQuery("d").run(p, outputs=ng.Outputs(edge_flows=True))
    assert result.delivered.tolist() == [[3, 3]]
    assert result.outputs.edge_flows.links[0, :, :, 0].tolist() == [[2, 1], [2, 1]]


def test_a_priority_cannot_mix_admission_after_resolving_its_scope():
    net = Network(("A", "B"), (0,), (1,), (10,), (1,))
    plain = ng.ForwardingModel(ng.ShortestPaths(), admission="none", name="default")
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("optimized"))
    first = _demand(0, 1, 4, name="first", model=plain)
    second = _demand(0, 1, 4, name="second", model=mesh)
    p = ng_prepare(net, demands={"d": (first, second)}, units=UnitsSettings(1))
    with pytest.raises(
        ng.InputError,
        match=r"priority 0 mixes first \(default, none\) and second \(gold, controlled\)",
    ):
        PlacementQuery("d").run(p)
    accepted = prepare(
        p.network,
        units=UnitsSettings(p.q),
        demands={"valid": (first, replace(second, priority=1))},
    )
    assert PlacementQuery("valid").run(accepted).delivered.tolist() == [[4, 4]]


@pytest.mark.parametrize(
    "count,direct,alternate,second_source,offer,expected,main_paths",
    [
        (4, 2, 4, 2, 6, 6, [1, 1, 0, 0]),
        (16, 15, 3, 1, 18, 17, [1] + [0] * 15),
    ],
)
def test_t2_candidate_is_bounded_by_physical_cuts_not_unlimited_design(
    count, direct, alternate, second_source, offer, expected, main_paths
):
    # A can send at most direct + alternate to T. With four entries,
    # two first-entry detours take the two remainder units (2 + 2).
    # With sixteen there is one first-entry detour and fifteen direct
    # entries. At 17 the detour takes 2 and leaves 1 for B→T→A. At 18
    # the second remainder would make the direct link carry 16 > 15.
    net = Network(
        ("A", "B", "T"),
        (0, 0, 1),
        (2, 1, 2),
        ((direct, 10), (alternate, 0), (alternate, 0)),
        (1, 1, 1),
    )
    mesh = ng.Mesh("m", count, ng.CentralizedTE("optimized"))
    default = ng.ForwardingModel(ng.ShortestPaths())
    p = ng_prepare(
        net,
        demands={
            "d": (
                _demand(0, 2, offer, name="a", model=mesh),
                _demand(second_source, 0, 1, name="b", model=default),
            )
        },
        units=UnitsSettings(1),
    )
    result = PlacementQuery("d").run(
        p,
        outputs=ng.Outputs(forwarding=True, edge_flows=True),
    )
    assert result.requested.tolist() == [[offer, 1]]
    assert result.delivered.tolist() == [[expected, 1]]
    a = result.outputs.forwarding[0].programs[0]
    assert [tunnel.hops[0].link for tunnel in a.tunnels] == main_paths
    assert result.outputs.edge_flows.links[0, 0, :, 0].tolist() == [
        direct,
        expected - direct,
        expected - direct,
    ]


def test_two_heads_keep_their_own_injection_when_the_first_lsp_is_withdrawn():
    net = Network(
        ("S0", "S1", "T", "M"),
        (0, 1, 3),
        (3, 2, 2),
        (5, 5, 5),
        (1, 1, 1),
        node_switchover=(True, False, False, False),
    )
    mesh = ng.Mesh("m", 1, ng.CentralizedTE("equal"))
    row = Demand("d", 10, ng.Flow((0, 1), (2,)), mesh)
    p = ng_prepare(net, demands={"d": (row,)}, units=UnitsSettings(1))
    source = PlacementQuery("d").run(p, outputs=ng.Outputs(forwarding=True))
    kept = source.outputs.forwarding[0]._run(
        cases=(ng.Case(links=(2,)),),
        outputs=ng.Outputs(by_source=True, by_tunnel=True),
    )
    assert kept.delivered.tolist() == [[5]]
    assert kept.source_drops.tolist() == [[5]]
    assert kept.edge_drops.tolist() == [[0]]
    assert [
        (item.source, item.delivered, item.source_drops)
        for item in kept.outputs.by_source[0, 0]
    ] == [(0, 0, 5), (1, 5, 0)]
    assert [item.status for item in kept.outputs.by_tunnel[0, 0]] == ["failed", "up"]


def test_matching_sorted_fractions_cannot_certify_the_wrong_labels():
    # A→Q limits the common-source group to three. T1 uses branches B,C
    # and T2 uses C,D. At [2,1] both rows need the single Q→C unit.
    # At [1,2] the first uses B and the second uses one unit each at C,D.
    n = Network(
        ("A", "Q", "B", "C", "D", "T1", "T2"),
        (0, 1, 1, 1, 2, 3, 3, 4),
        (1, 2, 3, 4, 5, 5, 6, 6),
        (3, 2, 1, 1, 2, 2, 2, 2),
        (1,) * 8,
    )
    model = ng.ForwardingModel(ng.ShortestPaths())
    p = ng_prepare(
        n,
        demands={
            "d": (
                _demand(0, 5, 2, name="a", model=model),
                _demand(0, 6, 2, name="b", model=model),
            )
        },
        units=UnitsSettings(1),
    )
    value = PlacementQuery("d").run(p, outputs=ng.Outputs(edge_flows=True))
    assert value.delivered.tolist() == [[1, 2]]
    assert sorted(value.delivered[0]) == [1, 2]
    assert value.outputs.edge_flows.links[0, :, :4, 0].tolist() == [
        [1, 1, 0, 0],
        [2, 0, 1, 1],
    ]


def test_saturation_boundary_does_not_cross_a_failed_attachment_to_other_traffic():
    net = Network(("A", "B", "T"), (0, 1, 0), (1, 2, 2), (4, 2, 2), (1, 1, 1))
    model = ng.ForwardingModel(ng.ShortestPaths())
    p = ng_prepare(
        net,
        demands={
            "d": (
                _demand(1, 2, 2, model=model, name="first"),
                _demand(0, 2, 2, model=model, name="second", priority=1),
            )
        },
        units=UnitsSettings(1),
    )
    query = PlacementQuery("d")
    forwarding = query.run(p, outputs=ng.Outputs(forwarding=True)).outputs.forwarding[0]
    cases = (ng.Case(links=(0,)),)
    outputs = ng.Outputs(saturated_boundary_edges=True)
    for result in (
        query.run(p, cases=cases, outputs=outputs),
        forwarding._run(cases=cases, outputs=outputs),
    ):
        assert result.delivered.tolist() == [[2, 2]]
        assert result.outputs.saturated_boundary_edges[0, 1] == (ng.DirectedLink(2, 0),)


def test_dead_group_caps_belong_to_the_computed_case():
    from fractions import Fraction

    from tests.controller.helpers import controller_inputs, demand, physical_case, tree

    links = [("S", f"A{i}", 100, 1) for i in range(1, 5)] + [
        (f"A{i}", "T", 100, 2) for i in range(1, 5)
    ]
    groups = tree(
        "S", (1, [(1, "S|A1|0"), (1, "S|A2|0")]), (1, [(1, "S|A3|0"), (1, "S|A4|0")])
    )
    p = controller_inputs(
        links,
        "^A",
        "^(S|T)$",
        [demand("^S$", "^T$", 300)],
        scope="group",
        trees={"s": groups},
    ).prepare()
    only_b = physical_case(p, links=("S|A1|0", "S|A2|0"))
    query = PlacementQuery("d")
    value = query.run(p, cases=(ng.Case(), only_b))
    assert value.delivered.tolist() == [[300], [0]]
    assert value.dead_caps[0] == ()
    indices = p._topology.node_id_by_name
    assert value.dead_caps[1] == (
        ng.DeadCap(indices["T"], indices["S"], 0, Fraction(1, 2)),
    )


def test_pooled_switched_head_cannot_move_an_injection_to_a_different_source():
    net = Network(
        ("S0", "S1", "T", "M"),
        (0, 1, 3),
        (3, 2, 2),
        (10, 10, 10),
        (1, 1, 1),
        node_switchover=(True, True, False, False),
    )
    mesh = ng.Mesh("m", 2, ng.CentralizedTE("optimized"))
    row = Demand("d", 16, ng.Flow((0, 1), (2,)), mesh)
    p = ng_prepare(net, demands={"d": (row,)}, units=UnitsSettings(1))
    q = PlacementQuery("d")
    a = q.run(p, outputs=ng.Outputs(forwarding=True))
    cases = (ng.Case(links=(2,)),)
    replayed = a.outputs.forwarding[0]._run(
        cases=cases, outputs=ng.Outputs(by_source=True)
    )
    assert q.run(p, cases=cases).delivered.tolist() == [[10]]
    assert replayed.delivered.tolist() == [[8]]
    assert replayed.source_drops.tolist() == [[8]]
    assert replayed.edge_drops.tolist() == [[0]]
    assert [
        (item.source, item.delivered, item.source_drops)
        for item in replayed.outputs.by_source[0, 0]
    ] == [(0, 0, 8), (1, 8, 0)]


def test_a_drop_can_release_service_for_one_priority_and_remove_it_from_the_next():
    net = Network(
        ("A", "B", "X", "Y", "Z"), (0, 1, 2, 3), (2, 2, 3, 4), (10,) * 4, (1,) * 4
    )
    controlled = ng.ForwardingModel(ng.ShortestPaths())
    p = ng_prepare(
        net,
        demands={
            "d": (
                _demand(0, 3, 10, name="a"),
                _demand(1, 4, 10, name="b"),
                _demand(3, 4, 10, name="c", model=controlled, priority=1),
            )
        },
        units=UnitsSettings(1),
    )
    a = PlacementQuery("d").run(p, outputs=ng.Outputs(forwarding=True))
    assert a.delivered.tolist() == [[5, 5, 5]]
    replayed = a.outputs.forwarding[0]._run(
        cases=(ng.Case(capacities={ng.DirectedLink(0, 0): 0}),),
        outputs=ng.Outputs(drops_by_edge=True),
    )
    assert replayed.requested.tolist() == [[10, 10, 5]]
    assert replayed.delivered.tolist() == [[0, 10, 0]]
    assert replayed.outputs.drops_by_edge[0, 0] == (
        ng.EdgeAmount(ng.DirectedLink(0, 0), 10),
    )
    assert replayed.outputs.drops_by_edge[0, 2] == (
        ng.EdgeAmount(ng.DirectedLink(3, 3), 5),
    )
