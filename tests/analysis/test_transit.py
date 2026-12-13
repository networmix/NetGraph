"""Routing-domain transit is a policy exclusion, not a topology failure."""

import netgraph_core as core
import pytest

import ngraph as ng
from ngraph.analysis.capacity import CapacityQuery, _run_capacity
from ngraph.analysis.controller import ControllerSetup
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.placement import PlacementQuery, policy_roster, remove_policies
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network, RoutingDomain
from ngraph.model.demand import Demand, PinnedDAG, Split
from tests.prepared import prepare as ng_prepare
from tests.prepared import run_scale

AB = ng.Flow((0,), (2,))
AX = ng.Flow((0,), (1,))
SP = ng.ForwardingModel(ng.ShortestPaths())
UNITS = UnitsSettings(1)
AX_EDGE, XB_EDGE, AB_EDGE = (ng.DirectedLink(i, n) for i, n in enumerate((0, 1, 0)))


def middle(transit=False, *other):
    return (
        RoutingDomain((0,), True),
        RoutingDomain((1,), transit),
        RoutingDomain((2,), True),
        *other,
    )


def triangle(domains=None):
    return Network(
        ("A", "X", "B"),
        (0, 1, 0),
        (1, 2, 2),
        (10, 10, 4),
        (1, 1, 10),
        routing_domains=middle() if domains is None else domains,
    )


def roster(network, *demands):
    return ng_prepare(network, demands={"d": demands}, units=UNITS)


@pytest.mark.parametrize(
    "routing", [SP, ng.Mesh("te", 1, ng.CentralizedTE("optimized"))]
)
def test_one_policy_uses_open_or_barred_route(routing):
    for transit, amount, loads in (
        (True, 10, [[10, 0], [10, 0], [0, 0]]),
        (False, 4, [[0, 0], [0, 0], [4, 0]]),
    ):
        prepared = roster(triangle(middle(transit)), Demand("ab", 10, AB, routing))
        result = PlacementQuery("d").run(
            prepared, outputs=ng.Outputs(edge_flows=True, residual=True)
        )
        assert result.delivered.tolist() == [[amount]]
        assert result.outputs.edge_flows.links[0, 0].tolist() == loads


def test_ordered_policies_keep_their_own_masks():
    prepared = roster(triangle(), Demand("ab", 10, AB, SP), Demand("ax", 10, AX, SP))
    bound = prepared.rosters["d"]
    topology = bound._topology
    ledger, policies = policy_roster(topology, bound._demands, topology.disabled)
    try:
        results = core.apply_actions(
            ledger,
            [core.Replace(policy, 10) for policy in policies],
            mode=core.BatchMode.ORDERED,
        )
        assert [row.delivered for row in results] == [4, 10]
        assert [
            ledger.carried()[topology._directed_edge(e)]
            for e in (AX_EDGE, XB_EDGE, AB_EDGE)
        ] == [10, 0, 4]
    finally:
        remove_policies(policies)


@pytest.mark.parametrize("grouped", [True, False])
def test_expanded_demand_uses_each_leafs_own_endpoints(grouped):
    network = Network(
        ("s", "x", "t1", "t2"),
        (0, 1, 1, 0),
        (1, 2, 3, 3),
        (10,) * 4,
        (1, 1, 1, 10),
        routing_domains=(RoutingDomain((1, 2)),),
    )
    first, second = ng.Flow((0,), (2,)), ng.Flow((0,), (3,))
    demands = (
        (Demand("split", 10, Split((first, second)), SP),)
        if grouped
        else (Demand("first", 5, first, SP), Demand("second", 5, second, SP))
    )
    answer = PlacementQuery("d").run(
        roster(network, *demands), outputs=ng.Outputs(edge_flows=True)
    )
    assert answer.delivered.tolist() == [[5, 5]]
    assert answer.outputs.edge_flows.links[0].tolist() == [
        [[5, 0], [5, 0], [0, 0], [0, 0]],
        [[0, 0], [0, 0], [0, 0], [5, 0]],
    ]


def test_membership_is_a_union_not_a_global_node_failure():
    for domains, delivered in (
        (middle(), 4),
        (middle(False, RoutingDomain((1,), True)), 10),
        (middle(False, RoutingDomain((0, 1))), 10),
        (middle(False, RoutingDomain((1, 2))), 10),
        ((), 10),
    ):
        query = CapacityQuery((AB,), forwarding=SP)
        result = query.run(ng_prepare(triangle(domains), units=UNITS))
        assert result.delivered.tolist() == [[delivered]]


def test_capacity_pairs_keep_distinct_masks_costs_and_cases():
    # Both pairs end at B. X is open to X→B but barred to A→B.
    xb = ng.Flow((1,), (2,))
    prepared = ng_prepare(triangle(), units=UNITS)
    result = CapacityQuery((AB, xb), forwarding=SP).run(
        prepared,
        outputs=ng.Outputs(cost_distribution=True, residual=True),
        cases=(ng.Case(), ng.Case(edges=(AB_EDGE,)), ng.Case(capacities={2: 2})),
        workers=2,
    )
    assert result.delivered.tolist() == [[4, 10], [0, 10], [2, 10]]
    for i, ab in enumerate((4, 0, 2)):
        a, x = result.outputs.cost_distribution[i]
        assert [(b.cost, b.delivered_units) for b in a.bins] == (
            [(10, ab)] if ab else []
        )
        assert [(b.cost, b.delivered_units) for b in x.bins] == [(1, 10)]
    assert result.outputs.residual.links[0, 0, :2].tolist() == [[0, 0], [0, 0]]
    assert result.outputs.residual.links[0, 1, :2].tolist() == [[10, 10], [0, 10]]
    zero = CapacityQuery((AB,), forwarding=SP, offer=0).run(prepared)
    assert zero.delivered.tolist() == [[0]]


def test_retaining_first_hops_keeps_each_pairs_transit_mask():
    xb = ng.Flow((1,), (2,))
    prepared = ng_prepare(triangle(), units=UNITS)
    query = CapacityQuery(
        (AB, xb), forwarding=ng.ForwardingModel(ng.ShortestPaths(), admission="none")
    )
    expected = [[4, 10]]
    assert query.run(prepared, workers=1).delivered.tolist() == expected
    result = query.run(prepared, outputs=ng.Outputs(forwarding=True), workers=2)
    assert result.delivered.tolist() == expected
    replay = _run_capacity(
        prepared,
        query,
        (ng.Case(),),
        ng.Outputs(residual=True),
        1,
        deliveries=(ng.Case(),),
    )
    assert replay.delivered.tolist() == expected
    assert replay.outputs.residual.links[0, 0, :2].tolist() == [[0, 0], [0, 0]]
    assert replay.outputs.residual.links[0, 1, :2].tolist() == [[10, 10], [0, 10]]


@pytest.mark.parametrize(("transit", "amount"), [(True, 14), (False, 4)])
def test_combined_mesh_capacity_does_not_open_a_barred_router(transit, amount):
    network = Network(
        ("A", "X", "T", "U"),
        (0, 1, 0),
        (1, 2, 3),
        (10, 10, 4),
        (1, 1, 1),
        routing_domains=(RoutingDomain((1,), transit),),
    )
    query = CapacityQuery(
        (ng.Flow((0,), (2, 3)),),
        ng.Mesh("te", 1, ng.CentralizedTE("optimized")),
    )
    prepared = ng_prepare(network, queries=(query,), units=UNITS)
    result = query.run(prepared, outputs=ng.Outputs(forwarding=True, edge_flows=True))
    assert result.delivered.tolist() == [[amount]]
    assert result.outputs.edge_flows.links[0, 0, :, 0].tolist() == [
        10 if transit else 0,
        10 if transit else 0,
        4,
    ]


def test_max_scale_uses_the_same_roster_policies():
    query = MaxScaleQuery("d")
    settings = dict(resolution=1, up_to=2)
    for transit, scale in ((True, 2), (False, 1)):
        prepared = roster(triangle(middle(transit)), Demand("ab", 4, AB, SP))
        (answer,) = run_scale(
            query,
            prepared,
            **settings,
            probe_results=True,
            outputs=ng.Outputs(saturated_boundary_edges=True),
        )
        assert answer.scale == scale
        boundary = () if transit else (AB_EDGE,)
        assert answer.best.outputs.saturated_boundary_edges[0, 0] == boundary


def test_placement_cost_distribution_uses_each_flows_transit_mask():
    for transit, cost, amount in ((True, 2, 10), (False, 10, 4)):
        prepared = roster(triangle(middle(transit)), Demand("ab", 10, AB, SP))
        answer = PlacementQuery("d").run(
            prepared, outputs=ng.Outputs(cost_distribution=True)
        )
        report = answer.outputs.cost_distribution[0, 0]
        assert [(part.cost, part.delivered_units) for part in report.bins] == [
            (cost, amount)
        ]


@pytest.mark.parametrize("scope", ["next_hop", "all_routers"])
def test_installed_wcmp_does_not_restore_barred_routes(scope, monkeypatch):
    # X is outside the controller's IGP domain and barred for A→B. Only
    # Y may carry the flow. Removing the spur to Z leaves that path intact.
    network = Network(
        ("A", "X", "Y", "B", "Z"),
        (0, 1, 0, 2, 2),
        (1, 3, 2, 3, 4),
        (10, 10, 4, 4, 1),
        (1,) * 5,
        routing_domains=(RoutingDomain((1,)),),
    )
    forwarding = ng.ForwardingModel(ng.WCMPController(scope, (0, 2, 4), (3,)))
    prepared = roster(network, Demand("ab", 8, ng.Flow((0,), (3,)), forwarding))
    case_barred = []
    compile_leaf = ControllerSetup.leaf_config

    def observe(self, topology, table, endpoints, black_holes=None, *, barred=()):
        if black_holes is not None:
            case_barred.append(barred)
        return compile_leaf(
            self, topology, table, endpoints, black_holes, barred=barred
        )

    # The valid table itself cannot include X. Check that the failure-case
    # rebuild still carries the leaf's exclusions into the native program.
    monkeypatch.setattr(ControllerSetup, "leaf_config", observe)
    placed = PlacementQuery("d").run(
        prepared,
        cases=(ng.Case(), ng.Case(links=(4,))),
        outputs=ng.Outputs(forwarding=True, edge_flows=True),
    )
    loads = [[[0, 0], [0, 0], [4, 0], [4, 0], [0, 0]]]
    assert placed.delivered.tolist() == [[4], [4]]
    assert placed.outputs.edge_flows.links.tolist() == [loads, loads]
    healthy, failure = placed.outputs.forwarding
    for installed in (healthy, failure):
        answer = installed._run(outputs=ng.Outputs(edge_flows=True))
        assert answer.delivered.tolist() == [[4]]
        assert answer.outputs.edge_flows.links.tolist() == [loads]
    assert case_barred == [(prepared._physical.node_id_by_name["X"],)]


@pytest.mark.parametrize(
    "kind", ["nodes", "links", "route_support", "pinned_dag", "te_support"]
)
def test_authored_routes_and_used_supports_refuse_barred_router(kind):
    support = {"via": (AX_EDGE, XB_EDGE)}
    if kind == "pinned_dag":
        forwarding = ng.ForwardingModel(PinnedDAG("via"), supports=support)
        tail = ("routing", "support")
    elif kind == "te_support":
        forwarding = ng.ForwardingModel(
            ng.CentralizedTE("optimized", support="via"), supports=support
        )
        tail = ("routing", "support")
    else:
        route = {
            "nodes": ng.RouteSpec(nodes=(0, 1, 2)),
            "links": ng.RouteSpec(links=(0, 1)),
            "route_support": ng.RouteSpec(support="via", head=0),
        }[kind]
        forwarding = ng.ForwardingModel(
            ng.PinnedRoutes(("fast",)), routes={"fast": route}, supports=support
        )
        tail = ("routing", "routes", 0)
    demand = Demand("ab", 10, AB, forwarding)
    opened = PlacementQuery("d").run(roster(triangle(middle(True)), demand))
    assert opened.delivered.tolist() == [[10]]
    with pytest.raises(
        ng.InputError, match=r"barred router 'X'.*routing_domains\[1\]"
    ) as refusal:
        roster(triangle(), demand)
    assert refusal.value.path == ("demands", "d", 0, "forwarding", *tail)
    operand = {
        "pinned_dag": "support 'via'",
        "te_support": "support 'via'",
        "route_support": "route 'fast' (support 'via')",
    }.get(kind, "route 'fast'")
    assert refusal.value.reason == (
        f"{operand} traverses barred router 'X' in non-transit domain(s) routing_domains[1]"
    )


def test_pooled_leaf_uses_physical_sources_for_transit():
    # Y contributes 2 directly. A contributes 8 only if it owns X's domain.
    flow = ng.Flow((0, 3), (2,))
    routing = ng.Mesh("te", 5, ng.CentralizedTE("optimized"), up_to=True)
    for members, via_x in (((0, 1), 8), ((1,), 0)):
        net = Network(
            ("A", "X", "B", "Y"),
            (0, 1, 3),
            (1, 2, 2),
            (8, 8, 2),
            (1, 1, 1),
            routing_domains=(RoutingDomain(members),),
        )
        prepared = roster(net, Demand("pooled", 10, flow, routing))
        capacity = CapacityQuery((flow,), forwarding=routing).run(prepared)
        assert capacity.delivered.tolist() == [[via_x + 2]]
        assert capacity.ingress == (
            ng.SyntheticIngress(0, 0),
            ng.SyntheticIngress(0, 3),
        )
        answer = PlacementQuery("d").run(prepared, outputs=ng.Outputs(edge_flows=True))
        assert answer.delivered.tolist() == [[via_x + 2]]
        assert answer.outputs.edge_flows.links[0, 0].tolist() == [
            [via_x, 0],
            [via_x, 0],
            [2, 0],
        ]


def test_shared_mesh_sets_keep_transit_and_distinct_claims():
    mesh = ng.Mesh("te", 1, ng.CentralizedTE("optimized"))
    prepared = roster(
        triangle(),
        Demand("ab1", 3, AB, mesh),
        Demand("ab2", 3, AB, mesh),
        Demand("ax", 10, AX, mesh),
    )
    answer = PlacementQuery("d").run(
        prepared, outputs=ng.Outputs(edge_flows=True, forwarding=True)
    )
    for result in (
        answer,
        answer.outputs.forwarding[0]._run(outputs=ng.Outputs(edge_flows=True)),
    ):
        assert result.delivered.tolist() == [[2, 2, 10]]
        assert result.outputs.edge_flows.links[0].tolist() == [
            [[0, 0], [0, 0], [2, 0]],
            [[0, 0], [0, 0], [2, 0]],
            [[10, 0], [0, 0], [0, 0]],
        ]


def test_mesh_lsp_shared_by_distinct_leaves_is_allowed_to_both():
    # The combined leaf may use X, but its A→B LSP also serves the leaf
    # with B as its only destination. Both can use AB. Only the combined
    # leaf has the A→X set, so it can also put ten units on AX.
    mesh = ng.Mesh("te", 1, ng.CentralizedTE("optimized"))
    prepared = roster(
        triangle(),
        Demand("ab", 3, AB, mesh),
        Demand("combined", 11, ng.Flow((0,), (1, 2)), mesh),
    )
    answer = PlacementQuery("d").run(prepared, outputs=ng.Outputs(edge_flows=True))
    assert answer.delivered.tolist() == [[3, 11]]
    assert answer.outputs.edge_flows.links[0].tolist() == [
        [[0, 0], [0, 0], [3, 0]],
        [[10, 0], [0, 0], [1, 0]],
    ]


def test_ordinary_flow_keeps_transit_mask_in_a_mesh_batch():
    mesh = ng.Mesh("te", 1, ng.CentralizedTE("optimized"))
    prepared = roster(triangle(), Demand("ab", 10, AB, SP), Demand("ax", 5, AX, mesh))
    answer = PlacementQuery("d").run(prepared, outputs=ng.Outputs(edge_flows=True))
    assert answer.delivered.tolist() == [[4, 5]]
    assert answer.outputs.edge_flows.links[0].tolist() == [
        [[0, 0], [0, 0], [4, 0]],
        [[5, 0], [0, 0], [0, 0]],
    ]


def test_fair_placement_preserves_distinct_masks_when_offers_do_not_fit():
    # Neither relaxation may move A→B onto X; A→X does not compete for AB.
    routing = ng.ForwardingModel(ng.CentralizedTE("optimized"))
    prepared = roster(
        triangle(), Demand("ab", 10, AB, routing), Demand("ax", 10, AX, routing)
    )
    answer = PlacementQuery("d").run(
        prepared,
        outputs=ng.Outputs(
            edge_flows=True, residual=True, saturated_boundary_edges=True
        ),
    )
    assert answer.delivered.tolist() == [[4, 10]]
    assert answer.outputs.edge_flows.links[0].tolist() == [
        [[0, 0], [0, 0], [4, 0]],
        [[10, 0], [0, 0], [0, 0]],
    ]
    assert answer.outputs.residual.links[0].tolist() == [
        [[0, 0], [0, 0], [0, 4]],
        [[0, 10], [10, 10], [0, 4]],
    ]
    assert answer.outputs.saturated_boundary_edges[0, 0] == (AB_EDGE,)


def test_pinned_capacity_has_the_same_refusal_as_placement():
    forwarding = ng.ForwardingModel(
        ng.PinnedRoutes(("fast",)), routes={"fast": ng.RouteSpec(nodes=(0, 1, 2))}
    )
    query = CapacityQuery((AB,), forwarding=forwarding)
    assert query.run(
        ng_prepare(triangle(middle(True)), units=UNITS)
    ).delivered.tolist() == [[10]]
    with pytest.raises(
        ng.InputError, match="route 'fast' traverses barred router 'X'"
    ) as error:
        query.run(ng_prepare(triangle()))
    assert error.value.path == ("query", "forwarding", "routing", "routes", 0)
