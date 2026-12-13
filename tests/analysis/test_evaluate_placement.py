"""Exact placement and installed-forwarding witnesses."""

import pytest

import ngraph as ng
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand, Split
from tests.prepared import prepare as ng_prepare


def _prepared(network, offers, *, priorities=None, forwarding=None):
    if priorities is None:
        priorities = (0,) * len(offers)
    forwarding = forwarding or ng.ForwardingModel(ng.ShortestPaths())
    flow = ng.Flow((0,), (1,))
    demands = tuple(
        Demand(name, rate, flow, forwarding, priority)
        for name, rate, priority in zip("abc", offers, priorities, strict=False)
    )
    return ng_prepare(network, demands={"d": demands}, units=UnitsSettings(1))


@pytest.mark.parametrize("repair,edge", [(False, 1), (True, 0), (None, None)])
def test_two_links_install_and_evaluate(repair, edge):
    net = Network(
        ("A", "B"),
        (0, 0),
        (1, 1),
        (2, 10),
        (1, 1),
        node_local_repair=(repair, False),
    )
    p = _prepared(net, (12,))
    cases = (ng.Case(), ng.Case(links=(1,)))
    result = PlacementQuery("d").run(
        p,
        cases=cases,
        outputs=ng.Outputs(loads=True, forwarding=True),
    )
    assert result.delivered.tolist() == [[4], [2]]
    assert result.outputs.loads.tolist() == [[[2, 0], [2, 0]], [[2, 0], [0, 0]]]
    assert result.admission == ("controlled",)
    f = result.outputs.forwarding[0]
    assert f._run().requested.tolist() == [[4]]
    if edge is None:
        with pytest.raises(ng.InputError) as err:
            f._run(cases=cases)
        assert err.value.path == ("network", "node_local_repair", 0)
    else:
        replay = f._run(cases=cases, outputs=ng.Outputs(drops_by_edge=True))
        assert replay.reference.tolist() == [12]
        assert replay.requested.tolist() == [[4], [4]]
        assert replay.delivered.tolist() == [[4], [2]]
        assert replay.edge_drops.tolist() == [[0], [2]]
        assert replay.outputs.drops_by_edge[1, 0] == (
            ng.EdgeAmount(ng.DirectedLink(edge, 0), 2),
        )
        assert replay.admission == ("none",)


@pytest.mark.parametrize(
    "offers,capacity,expected",
    [
        ((10, 10), 9, [5, 4]),
        ((100, 1, 1), 2, [2, 0, 0]),
        ((16, 8), 12, [8, 4]),
        ((1, 3, 3), 3, [1, 1, 1]),
    ],
)
def test_indivisible_admission(offers, capacity, expected):
    net = Network(("A", "B"), (0,), (1,), (capacity,), (1,))
    result = PlacementQuery("d").run(_prepared(net, offers))
    assert result.requested.tolist() == [list(offers)]
    assert result.delivered.tolist() == [expected]


@pytest.mark.parametrize("priorities,expected", [((0, 0), [5, 5]), ((0, 1), [8, 2])])
def test_priority_on_a_survivor(priorities, expected):
    net = Network(
        ("A", "B"),
        (0, 0),
        (1, 1),
        (10, 10),
        (1, 1),
        node_local_repair=(True, False),
    )
    result = PlacementQuery("d").run(
        _prepared(net, (8, 8), priorities=priorities),
        outputs=ng.Outputs(forwarding=True),
    )
    assert result.delivered.tolist() == [[8, 8]]
    replay = result.outputs.forwarding[0]._run(cases=(ng.Case(links=(1,)),))
    assert replay.delivered.tolist() == [expected]
    assert replay.requested.tolist() == [[8, 8]]


@pytest.mark.parametrize(
    "reaction,loads,drops",
    [
        (False, [8, 0], [0, 8]),
        (True, [0, 0], [8, 0]),
        (None, None, None),
    ],
)
def test_one_failed_tunnel_reacts_at_its_head(reaction, loads, drops):
    net = Network(
        ("S", "M", "T"),
        (0, 1),
        (1, 2),
        (8, 8),
        (1, 1),
        node_switchover=(reaction, False, False),
    )
    mesh = ng.Mesh("m", 1, ng.CentralizedTE("optimized"))
    d = Demand("m", 8, ng.Flow((0,), (2,)), mesh)
    p = ng_prepare(net, demands={"d": (d,)}, units=UnitsSettings(1))
    computed = PlacementQuery("d").run(
        p, outputs=ng.Outputs(forwarding=True, plan=True)
    )
    assert computed.delivered.tolist() == [[8]]
    f = computed.outputs.forwarding[0]
    assert f.programs[0].tunnels[0].hops == (
        ng.DirectedLink(0, 0),
        ng.DirectedLink(1, 1),
    )
    case = ng.Case(links=(1,))
    if reaction is None:
        with pytest.raises(ng.InputError) as err:
            f._run(cases=(case,))
        assert err.value.path == ("network", "node_switchover", 0)
    else:
        r = f._run(
            cases=(case,), outputs=ng.Outputs(loads=True, by_tunnel=True, plan=True)
        )
        assert r.delivered.tolist() == [[0]]
        assert r.source_drops.tolist() == [[drops[0]]]
        assert r.edge_drops.tolist() == [[drops[1]]]
        assert r.outputs.loads[0, :, 0].tolist() == loads
        (tunnel,) = r.outputs.by_tunnel[0, 0]
        assert tunnel.status == ("failed" if reaction else "blackholed")
        assert r.outputs.plan[0, 0] == ng.Unavailable("inapplicable")


def test_square_mesh_ranked_remainder():
    from fractions import Fraction
    from itertools import permutations

    net = Network(
        ("N1", "N2", "N3", "N4"),
        (0, 0, 0, 1, 1, 2),
        (1, 2, 3, 2, 3, 3),
        (2, 1, 2, 2, 1, 2),
        (1,) * 6,
    )
    forwarding = ng.ForwardingModel(ng.ShortestPaths())
    flows = tuple(ng.Flow((a,), (b,)) for a, b in permutations(range(4), 2))
    demand = Demand("baseline", 12, Split(flows), forwarding)
    p = ng_prepare(
        net, demands={"d": (demand,)}, units=UnitsSettings(Fraction(1, 2**17))
    )
    result = PlacementQuery("d").run(p, cases=(ng.Case(links=(3,)),))
    amounts = {
        (row.flow.sources[0], row.flow.destinations[0]): int(value)
        for row, value in zip(result.rows, result.delivered[0], strict=True)
    }
    assert amounts[2, 1] == 87_382
    assert amounts[3, 1] == 87_381


def test_reduced_direction_zero_is_not_a_visible_failure():
    net = Network(("A", "B"), (0, 0), (1, 1), (6, 10), (1, 1))
    p = _prepared(net, (10,))
    q = PlacementQuery("d")
    zero = ng.Case(capacities={ng.DirectedLink(1, 0): 0})
    result = q.run(p, cases=(ng.Case(), zero), outputs=ng.Outputs(forwarding=True))
    assert result.delivered.tolist() == [[10], [6]]
    replay = result.outputs.forwarding[0]._run(cases=(zero,))
    assert replay.delivered.tolist() == [[5]]
    assert replay.edge_drops.tolist() == [[5]]
    with pytest.raises(ng.InputError, match="direction already has an override"):
        q.run(p, cases=(ng.Case(capacities={0: 2, ng.DirectedLink(0, 0): 2}),))


@pytest.mark.parametrize(
    "admission,expected", [("none", [1, 9]), ("controlled", [2, 8])]
)
def test_controlled_admission_is_not_loss_sharing(admission, expected):
    net = Network(("A", "B", "X", "T"), (0, 1, 2), (2, 2, 3), (2, 10, 10), (1, 1, 1))
    forwarding = ng.ForwardingModel(ng.ShortestPaths(), admission=admission)
    demands = (
        Demand("a", 10, ng.Flow((0,), (3,)), forwarding),
        Demand("b", 10, ng.Flow((1,), (3,)), forwarding),
    )
    bound = ng_prepare(net, demands={"d": demands}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(bound, outputs=ng.Outputs(loads=True))
    assert result.delivered.tolist() == [expected]
    assert result.admitted.tolist() == [[10, 10] if admission == "none" else [2, 8]]
    assert result.outputs.loads[0, 2].tolist() == [10, 0]


def test_named_defaults_and_mesh_have_distinct_load_scopes():
    net = Network(("A", "B"), (0,), (1,), (10,), (1,))
    left = ng.ForwardingModel(ng.ShortestPaths(), name="left")
    right = ng.ForwardingModel(ng.ShortestPaths(), name="right")
    mesh = ng.Mesh("left", 1, ng.CentralizedTE("optimized"))
    flow = ng.Flow((0,), (1,))
    demands = (
        Demand("a", 2, flow, left),
        Demand("b", 7, flow, right),
        Demand("c", 1, flow, mesh),
    )
    bound = ng_prepare(net, demands={"d": demands}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(
        bound, outputs=ng.Outputs(loads=True, edge_flows=True)
    )
    assert result.scopes == (left, right, mesh)
    assert result.scope_of.tolist() == [0, 1, 2]
    assert result.outputs.scope_loads.tolist() == [[[[2, 0]], [[7, 0]], [[1, 0]]]]
    assert result.outputs.loads.tolist() == [[[10, 0]]]
    assert (result.outputs.edge_flows.links.sum(axis=1) == result.outputs.loads).all()


def test_semantic_ranks_do_not_follow_declaration_order():
    net = Network(("A", "B"), (0,), (1,), (9,), (1,))
    fwd = ng.ForwardingModel(ng.ShortestPaths())
    pair = ng.Flow((0,), (1,))
    for ids in (("x[10]", "x[2]"), ("x[2]", "x[10]")):
        demands = tuple(Demand(name, 10, pair, fwd) for name in ids)
        bound = ng_prepare(net, demands={"d": demands}, units=UnitsSettings(1))
        actual = PlacementQuery("d").run(bound)
        assert dict(zip(ids, actual.admitted[0], strict=True)) == {
            "x[2]": 5,
            "x[10]": 4,
        }


def test_empty_repeated_cases_zero_ask_and_read_only_arrays():
    net = Network(("A", "B"), (0,), (1,), (2,), (1,))
    p = _prepared(net, (0,))
    q = PlacementQuery("d")
    empty = q.run(p, cases=(), outputs=ng.Outputs(loads=True, forwarding=True))
    assert empty.delivered.shape == (0, 1)
    assert empty.outputs.loads.shape == (0, 1, 2)
    assert empty.outputs.forwarding == ()
    case = ng.Case(links=(0,))
    repeated = q.run(p, cases=(case, case), outputs=ng.Outputs(forwarding=True))
    assert repeated.cases == (case, case)
    assert repeated.requested.tolist() == [[0], [0]]
    assert repeated.delivered.tolist() == [[0], [0]]
    with pytest.raises(ValueError):
        repeated.delivered[0, 0] = 100


def test_metric_reorders_parallel_edges_without_changing_physical_keys():
    net = Network(("A", "B"), (0, 0), (1, 1), (10, 10), (1, 2))
    p = _prepared(net, (8,))
    case = ng.Case(metrics={ng.DirectedLink(0, 0): 3})
    result = PlacementQuery("d").run(
        p, cases=(case,), outputs=ng.Outputs(loads=True, forwarding=True)
    )
    assert result.outputs.loads.tolist() == [[[0, 0], [8, 0]]]
    f = result.outputs.forwarding[0]
    with pytest.raises(
        ng.InputError, match="an installed forwarding does not route again"
    ):
        f._run(cases=(case,))
    replay = f._run(
        cases=(ng.Case(links=(1,)),), outputs=ng.Outputs(drops_by_edge=True)
    )
    assert replay.delivered.tolist() == [[0]]
    assert replay.outputs.drops_by_edge[0, 0] == (
        ng.EdgeAmount(ng.DirectedLink(1, 0), 8),
    )


def test_removed_evaluation_names_are_unknown():
    with pytest.raises(TypeError, match="unexpected keyword argument 'states'"):
        PlacementQuery("d", states=("stale",))
    with pytest.raises(TypeError, match="unexpected keyword argument 'interaction'"):
        PlacementQuery("d", interaction="ordered")
    with pytest.raises(TypeError, match="unexpected keyword argument 'program'"):
        ng.Outputs(program=True)
    with pytest.raises(AttributeError, match="has no attribute 'place'"):
        _ = ng.place


def test_boundary_does_not_name_capacity_zero_in_a_replay():
    net = Network(("A", "B"), (0,), (1,), (2,), (1,))
    p = _prepared(net, (2,))
    f = (
        PlacementQuery("d")
        .run(p, outputs=ng.Outputs(forwarding=True))
        .outputs.forwarding[0]
    )
    result = f._run(
        cases=(ng.Case(capacities={ng.DirectedLink(0, 0): 0}),),
        outputs=ng.Outputs(saturated_boundary_edges=True, residual=True),
    )
    assert result.outputs.saturated_boundary_edges[0, 0] == ()
    assert result.outputs.residual.links[0, 0].tolist() == [[0, 2]]


def test_controller_cost_keeps_the_high_half_and_reports_an_exact_cut():
    amount = 2**32
    net = Network(("A", "B"), (0,), (1,), (amount,), (amount,))
    fwd = ng.ForwardingModel(ng.CentralizedTE("optimized"))
    result = PlacementQuery("d").run(
        _prepared(net, (amount,), forwarding=fwd),
        outputs=ng.Outputs(cost=True, min_cut=True),
    )
    assert result.delivered.tolist() == [[amount]]
    assert result.outputs.cost[0, 0] == 2**64
    assert result.outputs.min_cut[0, 0] == (ng.DirectedLink(0, 0),)


def test_pooled_forwarding_keeps_physical_injections_and_head_identity():
    net = Network(
        ("S0", "S1", "T"),
        (0, 1),
        (2, 2),
        (5, 5),
        (1, 1),
        node_switchover=(False, False, False),
    )
    mesh = ng.Mesh("m", 2, ng.CentralizedTE("optimized"))
    d = Demand("d", 10, ng.Flow((0, 1), (2,)), mesh)
    p = ng_prepare(net, demands={"d": (d,)}, units=UnitsSettings(1))
    q = PlacementQuery("d")
    a = q.run(p, outputs=ng.Outputs(forwarding=True, by_source=True))
    f = a.outputs.forwarding[0]
    assert f.programs[0].sources == (ng.PoolHead(0),)
    assert a.outputs.by_source[0, 0][0].source == ng.PoolHead(0)
    assert a.admitted.tolist() == [[10]]
    cases = (ng.Case(links=(0,)),)
    result = f._run(cases=cases, outputs=ng.Outputs(drops_by_edge=True))
    assert result.requested.tolist() == [[10]]
    assert result.delivered.tolist() == [[5]]
    assert result.outputs.drops_by_edge[0, 0] == (
        ng.EdgeAmount(ng.DirectedLink(0, 0), 5),
    )
    assert q.run(p, cases=cases).admitted.tolist() == [[5]]


@pytest.mark.parametrize(
    "admission,expected", [("controlled", [5, 0]), ("none", [0, 10])]
)
def test_one_reserving_lsp_plans_at_full_offer_and_holds_actual_traffic(
    admission, expected
):
    net = Network(("A", "B"), (0,), (1,), (5,), (1,))
    fwd = ng.Mesh("m", 1, ng.DistributedTE(), admission=admission)
    result = PlacementQuery("d").run(
        _prepared(net, (10,), forwarding=fwd),
        outputs=ng.Outputs(plan=True, forwarding=True),
    )
    assert [int(result.delivered[0, 0]), int(result.source_drops[0, 0])] == expected
    plan = result.outputs.plan[0, 0]
    assert plan.design_demand == 10
    assert plan.total_reserved_bandwidth == (5 if admission == "controlled" else 0)
    (tunnel,) = result.outputs.forwarding[0].programs[0].tunnels
    assert tunnel.hops == (
        (ng.DirectedLink(0, 0),) if admission == "controlled" else None
    )


@pytest.mark.parametrize("case_index", [0, 2])
def test_replay_refuses_capacity_restored_above_source_graph(case_index):
    n = Network(("A", "B"), (0,), (1,), (10,), (1,))
    p = _prepared(n, (8,))
    cut = ng.Case(capacities={ng.DirectedLink(0, 0): 2})
    a = PlacementQuery("d").run(p, cases=(cut,), outputs=ng.Outputs(forwarding=True))
    f = a.outputs.forwarding[0]
    assert f._run(cases=(cut,)).delivered.tolist() == [[2]]
    with pytest.raises(
        ng.InputError,
        match="link 0 from A: target capacity 10 exceeds installed capacity 2",
    ) as refusal:
        f._run(cases=(*((cut,) * case_index), ng.Case()), workers=2)
    assert refusal.value.path == ("cases", case_index, "capacities", 0, 0)


def test_load_only_placement_does_not_hold_unneeded_case_graphs(monkeypatch):
    from weakref import ref

    from ngraph.analysis import cases

    real = cases._case_topology
    references = []

    def compile_variant(topology, changes, metrics=()):
        assert all(previous() is None for previous in references)
        result = real(topology, changes, metrics)
        references.append(ref(result.graph))
        return result

    monkeypatch.setattr(cases, "_case_topology", compile_variant)
    n = Network(("A", "B"), (0,), (1,), (10,), (1,))
    p = _prepared(n, (8,))
    result = PlacementQuery("d").run(
        p,
        cases=(ng.Case(capacities={0: 2}), ng.Case(capacities={0: 3})),
        outputs=ng.Outputs(loads=True),
        workers=1,
    )
    assert result.outputs.loads.tolist() == [[[2, 0]], [[3, 0]]]
    assert len(references) == 2 and all(value() is None for value in references)


def test_controlled_priority_reads_residual_and_boundary_after_joint_admission():
    net = Network(("a", "b", "t"), (0, 1), (1, 2), (10, 10), (1, 1))
    fwd = ng.ForwardingModel(ng.ShortestPaths())
    roster = (
        Demand("a", 8, ng.Flow((0,), (2,)), fwd),
        Demand("b", 8, ng.Flow((1,), (2,)), fwd),
        Demand("later", 3, ng.Flow((0,), (1,)), fwd, priority=1),
    )
    bound = ng_prepare(net, demands={"d": roster}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(
        bound, outputs=ng.Outputs(residual=True, saturated_boundary_edges=True)
    )
    assert result.delivered.tolist() == [[5, 5, 3]]
    assert result.outputs.residual.links.tolist() == [
        [[[5, 10], [0, 10]], [[5, 10], [0, 10]], [[2, 10], [0, 10]]]
    ]
    assert result.outputs.saturated_boundary_edges.tolist() == [
        [(ng.DirectedLink(1, 1),)] * 3
    ]


def test_placement_batches_reuse_one_pool_per_run(monkeypatch):
    from ngraph.analysis import placement

    create = placement.ThreadPoolExecutor
    starts = []

    def pool(*args, **kwargs):
        starts.append(kwargs["max_workers"])
        return create(*args, **kwargs)

    monkeypatch.setattr(placement, "ThreadPoolExecutor", pool)
    prepared = _prepared(Network(("A", "B"), (0,), (1,), (10,), (1,)), (8,))
    cases = (ng.Case(),) * 5
    computed = PlacementQuery("d").run(
        prepared, cases=cases, workers=2, outputs=ng.Outputs(forwarding=True)
    )
    installed = computed.outputs.forwarding[0]._run(cases=cases, workers=2)
    assert starts == [2, 2]
    assert computed.delivered.tolist() == installed.delivered.tolist() == [[8]] * 5


@pytest.mark.parametrize(
    "model",
    [
        ng.ForwardingModel(ng.ShortestPaths()),
        ng.ForwardingModel(ng.ShortestPaths(), admission="none"),
        ng.Mesh("te", 2, ng.CentralizedTE("equal")),
    ],
)
def test_single_scope_loads_equal_retained_flows_through_case_variants(model):
    from dataclasses import replace

    import numpy as np

    net = Network(
        ("a", "b", "c", "t"),
        (0, 0, 1, 2),
        (1, 2, 3, 3),
        (10, 4, 6, 8),
        (1, 2, 1, 1),
        node_local_repair=(False,) * 4,
        node_switchover=(False,) * 4,
    )
    p = _prepared(net, (8, 8), forwarding=model)
    same_graph = (ng.Case(), ng.Case(links=(2,)), ng.Case(nodes=(2,)), ng.Case())
    reduced = ng.Case(capacities={ng.DirectedLink(2, 1): 3})
    cases = (
        *same_graph,
        ng.Case(metrics={0: 6}),
        reduced,
        *same_graph,
    )
    outputs = ng.Outputs(
        **dict.fromkeys(
            (
                name
                for name in ng.Outputs.__dataclass_fields__
                if name != "delay_distribution"
            ),
            True,
        )
    )

    computed = PlacementQuery("d").run(p, cases=cases, outputs=outputs, workers=2)
    installed = computed.outputs.forwarding[0]._run(
        cases=(*same_graph, reduced),
        outputs=replace(outputs, forwarding=False, cost_distribution=False),
        workers=2,
    )
    for analysis in (computed, installed):
        out = analysis.outputs
        np.testing.assert_array_equal(
            out.scope_loads[:, 0], out.edge_flows.links.sum(axis=1)
        )
        np.testing.assert_array_equal(out.loads, out.scope_loads[:, 0])


def test_spindle_whole_unit_turns_keep_labelled_recipients():
    links = [(h, s) for h in (0, 1) for s in (2, 3, 4)]
    sources, targets = zip(*links, strict=True)
    net = Network(tuple("ABCDE"), sources, targets, (24,) * 6, (1,) * 6)
    pairs = ((0, 1), (1, 0), (2, 3), (2, 4), (3, 2), (3, 4), (4, 2), (4, 3))
    model = ng.ForwardingModel(ng.CentralizedTE("optimized"))
    rows = tuple(
        Demand(f"row[{i}]", 24, ng.Flow((src,), (dst,)), model)
        for i, (src, dst) in enumerate(pairs)
    )
    p = ng_prepare(net, demands={"d": rows[::-1]}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(p, outputs=ng.Outputs(loads=True, cost=True))
    assert dict(
        zip((row.demand for row in result.rows), result.delivered[0], strict=True)
    ) == dict(
        zip((row.id for row in rows), (16, 16, 16, 16, 16, 24, 16, 24), strict=True)
    )
    assert result.outputs.loads.tolist() == [[[24, 24]] * 6]
    assert sum(result.outputs.cost[0]) == 288
