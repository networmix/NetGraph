"""Public forwarding records and their graph-bound behavior."""

from fractions import Fraction

import netgraph_core as core
import pytest

import ngraph as ng
from ngraph import Outputs
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand, PinnedDAG
from tests.prepared import prepare as ng_prepare


def _placement(network, loads, *, q="auto", outputs=None, cases=None):
    query = PlacementQuery("traffic")
    p = ng_prepare(
        network, demands={"traffic": loads}, queries=(query,), units=UnitsSettings(q)
    )
    return query.run(
        p,
        workers=1,
        cases=(ng.Case(),) if cases is None else cases,
        outputs=ng.Outputs(
            edge_flows=outputs is not None and outputs.edge_flows,
            forwarding=outputs is not None and outputs.program,
            drops_by_edge=True,
            plan=True,
            cost=True,
        ),
    )


def _rows(result, case=0):
    from tests.placement_fixture import placement_readings

    return placement_readings(result._prepared, "traffic", result, case).rows


def _g01():
    net = Network(("S0", "S1", "T"), (0, 1), (2, 2), (2, 10), (1, 1))
    return net, ng.Flow((0, 1), (2,))


@pytest.mark.parametrize("offer", ["offer", "design_demand"])
def test_lossy_pool_moves_the_drop_to_physical_links(offer):
    net = Network(("S0", "S1", "T"), (0, 0, 1), (2, 2, 2), (1, 3, 1), (1, 2, 10))
    flow = ng.Flow((0, 1), (2,))
    mesh = ng.Mesh("m", 3, ng.CentralizedTE("optimized"), admission="none")
    demand = Demand("d", 30, flow, mesh)
    q = CapacityQuery((flow,), mesh, **{offer: 30})
    p = ng_prepare(
        net, demands={"traffic": (demand,)}, queries=(q,), units=UnitsSettings(1)
    )
    placed = PlacementQuery("traffic").run(
        p,
        workers=1,
        outputs=ng.Outputs(edge_flows=True, forwarding=True, drops_by_edge=True),
    )
    queried = q.run(
        p,
        workers=1,
        outputs=Outputs(edge_flows=True, forwarding=True, drops_by_edge=True),
    )
    for result in (placed, queried):
        assert result.delivered.tolist() == [[4]]
        assert result.outputs.drops_by_edge[0, 0] == (
            ng.EdgeAmount(ng.DirectedLink(0, 0), 9),
            ng.EdgeAmount(ng.DirectedLink(1, 0), 17),
        )


def test_a_named_support_includes_its_own_synthetic_ingress():
    net, flow = _g01()
    supported = ng.Mesh(
        "m",
        16,
        ng.CentralizedTE("optimized", support="to-t", prefer_headroom=True),
        supports={"to-t": (ng.DirectedLink(0, 0), ng.DirectedLink(1, 1))},
    )
    load = Demand("d", 12, flow, supported)
    q = CapacityQuery((flow,), supported)
    p = ng_prepare(net, demands={"traffic": (load,)}, queries=(q,))
    for result in (
        PlacementQuery("traffic").run(
            p, workers=1, outputs=ng.Outputs(drops_by_edge=True)
        ),
        q.run(p, workers=1),
    ):
        assert int(result.delivered[0, 0]) * p.q == Fraction(93623, 8192)


def test_support_augments_only_its_own_head_for_each_capacity_pair():
    net = Network(("a", "b", "c", "d", "t"), (0, 2), (4, 4), (2, 3), (1, 1))
    flows = (ng.Flow((0, 1), (4,)), ng.Flow((2, 3), (4,)))
    mesh = ng.Mesh(
        "m",
        1,
        ng.CentralizedTE("optimized", support="s"),
        supports={"s": (ng.DirectedLink(0, 0), ng.DirectedLink(1, 2))},
    )
    q = CapacityQuery(flows, mesh)
    p = ng_prepare(net, queries=(q,), units=UnitsSettings(1))
    value = q.run(p, workers=1, outputs=Outputs(forwarding=True))
    assert value.delivered.tolist() == [[2, 3]]
    (forwarding,) = value.outputs.forwarding
    assert [program.sources for program in forwarding.programs] == [
        (ng.PoolHead(0),),
        (ng.PoolHead(1),),
    ]
    for owner, program in enumerate(forwarding.programs):
        (tunnel,) = program.tunnels
        assert tunnel.hops[0].owner == owner


def test_written_up_to_256_mesh_delivers_twelve():
    net, flow = _g01()
    mesh = ng.Mesh(
        "shared", 256, ng.CentralizedTE("optimized", prefer_headroom=True), up_to=True
    )
    placement = _placement(net, (Demand("d", 12, flow, mesh),))
    (row,) = _rows(placement)
    assert row.result.delivered * Fraction(placement._prepared._topology.q) == 12


def test_up_to_count_maximizes_live_share_then_uses_smallest_count():
    net, flow = _g01()
    mesh = ng.Mesh("shared", 10, ng.CentralizedTE("optimized"), up_to=True)
    # With one-unit quantum the two paths pass 2 and 10. Counts 1–3 give
    # at most 10, 10, 10. Five wide tunnels and one narrow carry 12; 12
    # is also the bound for all larger counts, and design 13 cannot fit.
    (row,) = _rows(_placement(net, (Demand("d", 13, flow, mesh),), q=1))
    assert row.result.delivered == 12
    assert row.result.plan.tunnels_per_head == 6


def test_pinned_dag_pools_splits_where_pinned_routes_keep_them_separate():
    net = Network(
        ("s0", "s1", "m", "t"), (0, 1, 2, 2), (2, 2, 3, 3), (10,) * 4, (1,) * 4
    )
    flow = ng.Flow((0, 1), (3,))
    support = tuple(ng.DirectedLink(i, sender) for i, sender in enumerate((0, 1, 2, 2)))
    supports = {"s": support}
    models = (
        ng.ForwardingModel(PinnedDAG("s"), supports=supports),
        ng.ForwardingModel(
            ng.PinnedRoutes(("a", "b")),
            supports=supports,
            routes={
                name: ng.RouteSpec(head=head, support="s")
                for head, name in enumerate(("a", "b"))
            },
        ),
    )
    for model, expected in zip(models, ((1, 1), (2, 0)), strict=True):
        placed = _placement(
            net,
            (Demand("d", 2, flow, model),),
            q=1,
            outputs=core.OutputOptions(edge_flows=True),
        )
        (row,) = _rows(placed)
        assert row.result.delivered == 2
        assert (
            tuple(
                row.result.edge_flows[i]
                for i in placed._prepared._topology.link_edges[2:, 0]
            )
            == expected
        )


def test_pinned_residual_is_owned_and_reads_weighted_split():
    net = Network(("s", "t"), (0, 0), (1, 1), (10, 10), (1, 1))
    flow = ng.Flow((0,), (1,))
    snapshot = [[3, 0], [1, 0]]
    support = tuple(ng.DirectedLink(link, 0) for link in range(2))
    routing = ng.PinnedRoutes(("p",), "weighted", residual=snapshot)
    model = ng.ForwardingModel(
        routing,
        routes={"p": ng.RouteSpec(support="s", head=0)},
        supports={"s": support},
    )
    snapshot[0][0] = 0
    placed = _placement(
        net,
        (Demand("d", 4, flow, model),),
        q=1,
        outputs=core.OutputOptions(edge_flows=True),
    )
    (row,) = _rows(placed)
    assert row.result.delivered == 4
    topology = placed._prepared._topology
    assert tuple(row.result.edge_flows[i] for i in topology.link_edges[:, 0]) == (3, 1)
    graph = topology.graph
    from ngraph.analysis.programs import dag_from_edges

    dag = dag_from_edges(graph, topology.link_edges[:, 0])
    residual = [0] * graph.num_edges()
    residual[topology.link_edges[0, 0]], residual[topology.link_edges[1, 0]] = 3, 1
    program = core.ForwardingProgram.from_routes(
        graph,
        [0],
        [1],
        [core.RouteDefinition(0, dag)],
        allocation=core.RouteAllocation.WEIGHTED,
        weight_basis=core.WeightBasis.RESIDUAL_SNAPSHOT,
        residual=residual,
    )
    ledger = core.FlowLedger(graph)
    policy = core.FlowPolicy(
        ledger, [0], [1], core.FlowPolicyConfig(routing=core.Pinned(program))
    )
    try:
        native = policy.place(4, outputs=core.OutputOptions(edge_flows=True))
        assert native.edge_flows.tolist() == row.result.edge_flows.tolist()
    finally:
        policy.remove()


def test_link_walk_and_node_walk_deliver_the_same():
    net = Network(("a", "b", "t"), (1, 1), (0, 2), (4, 4), (1, 1))
    flow = ng.Flow((0,), (2,))
    for route in (ng.RouteSpec(links=(0, 1)), ng.RouteSpec(nodes=(0, 1, 2))):
        model = ng.ForwardingModel(ng.PinnedRoutes(("p",)), routes={"p": route})
        (row,) = _rows(_placement(net, (Demand("d", 5, flow, model),), q=1))
        assert row.result.delivered == 4


@pytest.mark.parametrize(("admission", "first_load"), [("controlled", 5), ("none", 10)])
def test_forwarding_name_does_not_change_delivery_loads_or_drops(admission, first_load):
    net = Network(("s", "m", "t"), (0, 1), (1, 2), (10, 5), (1, 1))
    flow = ng.Flow((0,), (2,))
    expected_drops = (
        {}
        if admission == "controlled"
        else {ng.DirectedLink(0, 0): 5, ng.DirectedLink(1, 1): 5}
    )
    for name in (None, "x"):
        forwarding = ng.ForwardingModel(
            ng.ShortestPaths(), admission=admission, name=name
        )
        result = _placement(
            net,
            (Demand("d", 15, flow, forwarding),),
            q=1,
            outputs=core.OutputOptions(edge_flows=True),
        )
        (row,) = _rows(result)
        refs = result._prepared._topology.edge_refs
        flows = dict(zip(refs, row.result.edge_flows, strict=True))
        drops = {refs[edge]: units for edge, units in row.result.edge_drops}
        assert row.result.delivered == 5
        assert flows == {
            ng.DirectedLink(0, 0): first_load,
            ng.DirectedLink(0, 1): 0,
            ng.DirectedLink(1, 1): 5,
            ng.DirectedLink(1, 2): 0,
        }
        assert drops == expected_drops


def test_optimized_shortest_paths_accepts_explicit_equal_sources():
    net, flow = _g01()
    for source_allocation, expected in (("equal", 4), (None, 10)):
        model = ng.ForwardingModel(ng.ShortestPaths("optimized", source_allocation))
        (row,) = _rows(_placement(net, (Demand("d", 10, flow, model),), q=1))
        assert row.result.delivered == expected


@pytest.mark.parametrize(
    "count,exc", [(1.2, ng.InputTypeError), (0, ng.InputError), (10001, ng.InputError)]
)
def test_bad_mesh_count_path(count, exc):
    with pytest.raises(exc) as err:
        ng.Mesh("m", count, ng.CentralizedTE("optimized"))
    assert err.value.path == ("count",)


def test_model_and_mesh_checks_have_their_own_paths():
    with pytest.raises(TypeError, match="routing"):
        ng.Mesh("m", 1)
    with pytest.raises(ng.InputError) as err:
        ng.ForwardingModel(ng.DistributedTE())
    assert err.value.path == ("routing",)
    assert "write it in a Mesh" in err.value.reason
    with pytest.raises(ng.InputError) as err:
        ng.ForwardingModel(ng.CentralizedTE("optimized", prefer_headroom=True))
    assert err.value.path == ("routing", "prefer_headroom")
    with pytest.raises(ng.InputError) as err:
        ng.Mesh("m", 1, ng.DistributedTE(), up_to=True)
    assert err.value.path == ("count",)
    assert "CentralizedTE only; write an exact count" in err.value.reason
    assert ng.Mesh("m", 1, ng.DistributedTE()).count == 1


@pytest.mark.parametrize(
    "bad",
    [
        core.FlowPolicyConfig(routing=core.ShortestPaths()),
        "SHORTEST_PATHS_ECMP",
        "SHORTEST_PATHS_ECMP_LOSSY",
        "SHORTEST_PATHS_WCMP",
        "SHORTEST_PATHS_MAXFLOW",
        "TE_MAXFLOW_UNLIM",
        "TE_ECMP_16_LSP",
        "TE_ECMP_UP_TO_256_LSP",
        ng.ShortestPaths(),
    ],
)
def test_demand_refuses_non_forwarding_at_roster_path(bad):
    net, flow = _g01()
    with pytest.raises(ng.InputTypeError) as err:
        ng_prepare(net, demands={"te": (Demand("d", 1, flow, bad),)})
    assert err.value.path == ("demands", "te", 0, "forwarding")
    assert err.value.reason == "write a ForwardingModel or a Mesh"


def test_mesh_roster_refusals_name_the_declarations():
    net = Network(("a", "b", "c", "t"), (0, 1, 2), (3, 3, 3), (2, 2, 2), (1, 1, 1))
    mesh = ng.Mesh("m", 1, ng.CentralizedTE("optimized"))
    left = Demand("left", 2, ng.Flow((0, 1), (3,)), mesh)
    for right, field, reason in (
        (
            Demand("right", 2, left.flows, ng.Mesh("m", 2, mesh.routing)),
            "forwarding",
            "two meshes named m",
        ),
        (
            Demand("right", 2, left.flows, mesh, 1),
            "priority",
            "mesh m carries priorities 0 and 1",
        ),
        (
            Demand("right", 2, ng.Flow((1, 2), (3,)), mesh),
            "forwarding",
            "head b to t belongs to two source sets of mesh m: left|0 and right|0",
        ),
    ):
        with pytest.raises(ng.InputError) as err:
            ng_prepare(net, demands={"te": (left, right)})
        assert err.value.path == ("demands", "te", 1, field)
        assert reason in err.value.reason
    right = Demand("right", 2, left.flows, ng.Mesh("m", 1, mesh.routing))
    rows = _rows(_placement(net, (left, right), q=1))
    # Equal optimized source sets and a common tail share one mesh head.
    assert rows[0].pool.head == rows[1].pool.head


def test_wcmp_refusals_and_positive_placement():
    net = Network(("s", "m", "t"), (0, 1), (1, 2), (4, 4), (1, 1))
    flow = ng.Flow((0,), (2,))
    first = ng.WCMPController(igp_domain=(1,), bgp_edge=(0, 2))
    model = ng.ForwardingModel(first)
    control = Demand("one", 4, flow, model)
    placed = _placement(net, (control,), q=1)
    assert _rows(placed)[0].result.delivered == 4
    with pytest.raises(ng.InputError) as err:
        ng.ForwardingModel(first, admission="none")
    assert err.value.path == ("admission",)
    with pytest.raises(ng.InputError, match="ask a placement") as err:
        CapacityQuery((flow,), model)
    assert err.value.path == ("query", "forwarding", "routing")
    second = ng.ForwardingModel(ng.WCMPController("all_routers", (1,), (0, 2)))
    with pytest.raises(ng.InputError) as err:
        ng_prepare(net, demands={"te": (control, Demand("two", 4, flow, second))})
    assert err.value.path == ("demands", "te", 1, "forwarding", "routing")
    child = ng.ControllerGroup(edge=ng.DirectedLink(0, 0))
    tree = ng.ForwardingGroup(0, (ng.ControllerGroup(children=(child,)),))
    with pytest.raises(ng.InputError, match="named twice") as err:
        ng.WCMPController(forwarding_groups=(tree, tree))
    assert err.value.path == ("forwarding_groups", 1, "router")


def test_capacity_preparation_checks_both_arity_classes():
    net = Network(("a", "b", "c", "t"), (0, 1, 2), (3, 3, 3), (2, 2, 2), (1, 1, 1))
    pairs = (ng.Flow((0,), (3,)), ng.Flow((1, 2), (3,)))
    invalid = ng.ForwardingModel(
        ng.ShortestPaths(multipath=False, tie_break="higher_capacity")
    )
    valid = ng.ForwardingModel(ng.ShortestPaths(multipath=False))
    for order in (pairs, pairs[::-1]):
        with pytest.raises(ValueError, match="requires tie_break=FEWER_HOPS"):
            ng_prepare(net, queries=(CapacityQuery(order, invalid),))
        ng_prepare(net, queries=(CapacityQuery(order, valid),))


@pytest.mark.parametrize(
    ("name", "replacement"),
    [
        ("FlowPolicyPreset", "ForwardingModel or a Mesh"),
        ("PRESETS", "ForwardingModel or Mesh"),
        ("SHORTEST_PATHS_ECMP", "ForwardingModel(ShortestPaths())"),
        ("SHORTEST_PATHS_ECMP_LOSSY", 'admission="none"'),
        ("SHORTEST_PATHS_WCMP", 'allocation="weighted"'),
        ("SHORTEST_PATHS_MAXFLOW", 'allocation="optimized"'),
        ("TE_MAXFLOW_UNLIM", "ForwardingModel(CentralizedTE"),
        ("TE_ECMP_16_LSP", "Mesh(name, 16"),
        ("TE_ECMP_UP_TO_256_LSP", "up_to=True"),
        ("TunnelCount", "Mesh(count="),
        ("AbsoluteCost", "max_metric="),
        ("CostStretch", "max_stretch="),
        ("SupportSpec", "DirectedLink"),
        ("WeightSpec", "(DirectedLink, weight)"),
        ("EdgeWeight", "(DirectedLink, weight)"),
        ("WeightBasis", "weights or residual"),
        ("GroupChild", "ControllerGroup"),
        ("PinnedProgram", "PinnedRoutes or PinnedDAG"),
    ],
)
def test_retired_public_names_are_unknown(name, replacement):
    assert name not in ng.__all__
    with pytest.raises(AttributeError) as err:
        getattr(ng, name)
    assert f"has no attribute {name!r}" in str(err.value)
    assert replacement not in str(err.value)


def test_capacity_reduction_below_pinned_residual_names_the_case_and_demand():
    net = Network(("s", "t"), (0,), (1,), (10,), (1,))
    flow = ng.Flow((0,), (1,))
    forwarding = ng.ForwardingModel(
        PinnedDAG("s", "weighted", residual=((3, 0),)),
        supports={"s": (ng.DirectedLink(0, 0),)},
    )
    load = Demand("web", 4, flow, forwarding)
    cases = ng.Case(), ng.Case(capacities={0: 2})
    with pytest.raises(ng.InputError) as err:
        _placement(net, (load,), q=1, cases=cases)
    assert err.value.path == ("cases", 1, "capacities", 0)
    assert err.value.reason == "below the residual snapshot of demand web"
    reduced = _placement(net, (load,), q=1, cases=(ng.Case(capacities={0: 3}),))
    assert _rows(reduced)[0].result.delivered == 3


def test_group_repair_uses_baseline_survivors_without_recomputing_group_caps():
    # Nominally each group takes half: group one goes via a,b and group two via c,d.
    # Losing a leaves convergence at 2:1:1, limited to 200 by b. Stale drops a's 75.
    # Repair prunes a and keeps the remaining equal member weights, so carries 300.
    net = Network(
        ("s", "a", "b", "c", "d", "t"),
        (0, 0, 0, 0, 1, 2, 3, 4),
        (1, 2, 3, 4, 5, 5, 5, 5),
        (100,) * 8,
        (1,) * 8,
        node_local_repair=(False,) * 6,
    )
    groups = tuple(
        ng.ControllerGroup(
            children=tuple(
                ng.ControllerGroup(edge=ng.DirectedLink(i, 0)) for i in links
            )
        )
        for links in ((0, 1), (2, 3))
    )
    control = ng.WCMPController(
        "group", (1, 2, 3, 4), (0, 5), (ng.ForwardingGroup(0, groups),)
    )
    load = Demand("web", 300, ng.Flow((0,), (5,)), ng.ForwardingModel(control))
    p = ng_prepare(net, demands={"d": (load,)}, units=UnitsSettings(1))
    query = PlacementQuery("d")
    cut = ng.Case(links=(0,))
    computed = query.run(p, cases=(cut,), workers=1)
    assert computed.delivered.tolist() == [[200]]
    (installed,) = query.run(p, outputs=ng.Outputs(forwarding=True)).outputs.forwarding
    assert isinstance(installed, ng.Forwarding)
    assert installed._run(cases=(cut,), workers=1).delivered.tolist() == [[225]]
    repaired_net = Network(
        net.node_names,
        net.link_source,
        net.link_target,
        net.link_capacity,
        net.link_metric,
        node_local_repair=(True, False, False, False, False, False),
    )
    repaired = ng_prepare(repaired_net, demands={"d": (load,)}, units=UnitsSettings(1))
    (installed,) = query.run(
        repaired, outputs=ng.Outputs(forwarding=True)
    ).outputs.forwarding
    assert isinstance(installed, ng.Forwarding)
    assert installed._run(cases=(cut,), workers=1).delivered.tolist() == [[300]]


@pytest.mark.parametrize(
    ("make", "keyword", "replacement"),
    [
        (ng.ShortestPaths, "weight_basis", "edge_weights"),
        (
            lambda **kw: PinnedDAG("s", **kw),
            "weight_basis",
            "edge_weights or residual",
        ),
        (
            lambda **kw: ng.PinnedRoutes(("r",), **kw),
            "weight_basis",
            "edge_weights or residual",
        ),
        (lambda **kw: ng.PinnedRoutes(("r",), **kw), "admission", "ForwardingModel"),
        (
            lambda **kw: ng.CentralizedTE("optimized", **kw),
            "tunnel_count",
            "count and up_to on a Mesh",
        ),
        (ng.DistributedTE, "tunnel_count", "exact count on a Mesh"),
        (ng.DistributedTE, "cost_ceiling", "max_metric or max_stretch"),
        (lambda **kw: ng.RouteSpec(nodes=(0, 1), **kw), "edges", "write links"),
        (
            lambda **kw: CapacityQuery(
                (_g01()[1],), ng.ForwardingModel(ng.ShortestPaths()), **kw
            ),
            "config",
            "write forwarding=",
        ),
        (
            lambda **kw: ng_prepare(_g01()[0], **kw),
            "controller",
            "write ForwardingModel(WCMPController(",
        ),
        (ng.WCMPController, "domain", "igp_domain and bgp_edge"),
    ],
)
def test_retired_arguments_are_unknown(make, keyword, replacement):
    marker = object()
    with pytest.raises(
        TypeError, match=f"unexpected keyword argument '{keyword}'"
    ) as err:
        make(**{keyword: marker})
    assert replacement not in str(err.value)
    assert make() is not None


def test_distributed_mesh_refuses_a_support():
    supports = {"s": (ng.DirectedLink(0, 0),)}
    with pytest.raises(ng.InputError) as err:
        ng.Mesh("m", 1, ng.DistributedTE(), supports=supports)
    assert err.value.path == ("supports",)
    assert err.value.reason == "only CentralizedTE reads a support"
    assert err.value.value == supports
    assert ng.Mesh("m", 1, ng.DistributedTE()).supports == {}
    assert (
        ng.Mesh(
            "m", 1, ng.CentralizedTE("optimized", support="s"), supports=supports
        ).supports
        == supports
    )
