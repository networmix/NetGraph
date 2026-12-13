"""Demand restrictions narrow only their own rows and stay on the install graph."""

from dataclasses import replace
from fractions import Fraction

import pytest
from netlab_model import ask, attach, build_model

import ngraph as ng
from ngraph import frontend
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network, RoutingDomain
from ngraph.model.demand import Demand, PinnedDAG, Split
from tests.prepared import prepare as ng_prepare
from tests.prepared import run_scale

AC = ng.Flow((0,), (2,))
SP = ng.ForwardingModel(ng.ShortestPaths())
QUANTUM = UnitsSettings(1)
FIT = PlacementQuery("r")
L = ng.DirectedLink(0, 0)
AB = ng.DirectedLink(1, 0)
EXCLUDE_L = ng.Elements(links=(0,))


def triangle():
    return Network(("A", "B", "C"), (0, 0, 1), (2, 1, 2), (10,) * 3, (1,) * 3)


def prepared(net, *demands):
    return ng_prepare(net, demands={"r": demands}, units=QUANTUM)


def one_link(capacity):
    return Network(("A", "C"), (0,), (1,), (capacity,), (1,))


def test_leased_link_placement_and_scale():
    user = Demand("user", 6, AC, SP)
    bulk = Demand("bulk", 8, AC, SP, priority=1, exclude=EXCLUDE_L)
    net = triangle()
    p = prepared(net, user, bulk)
    cases = ng.Case(), ng.Case(links=(1,))
    placed = FIT.run(p, cases=cases, workers=2, outputs=ng.Outputs(edge_flows=True))
    assert placed.delivered.tolist() == [[6, 8], [6, 0]]
    assert placed.outputs.edge_flows.links.tolist() == [
        [[[6, 0], [0, 0], [0, 0]], [[0, 0], [8, 0], [8, 0]]],
        [[[6, 0], [0, 0], [0, 0]], [[0, 0], [0, 0], [0, 0]]],
    ]
    assert placed.termination[1, 1] == ng.Termination.NO_ROUTE
    unrestricted = prepared(net, user, replace(bulk, exclude=ng.Elements()))
    assert FIT.run(unrestricted, cases=cases).delivered.tolist() == [[6, 4], [6, 4]]
    automatic = ng_prepare(net, demands={"r": (user, bulk)})
    control = ng_prepare(
        net, demands={"r": (user, replace(bulk, exclude=ng.Elements()))}
    )
    healthy, cut = run_scale(MaxScaleQuery("r"), automatic, cases=cases)
    assert healthy.scale == Fraction(5, 4)
    assert [units * healthy.best.q for units in healthy.best.delivered[0].tolist()] == [
        Fraction(15, 2),
        10,
    ]
    assert cut.scale is None and cut.best is None
    assert [a.scale for a in run_scale(MaxScaleQuery("r"), control, cases=cases)] == [
        Fraction(71, 100),
        Fraction(71, 100),
    ]


def test_one_direction_leaves_the_reverse_and_keeps_each_leaf_restricted():
    flow = Split((AC, ng.Flow((2,), (0,))))
    p = prepared(
        triangle(), Demand("both", 16, flow, SP, exclude=ng.Elements(edges=(L,)))
    )
    result = FIT.run(p, outputs=ng.Outputs(edge_flows=True))
    assert result.delivered.tolist() == [[8, 8]]
    assert result.outputs.edge_flows.links[0].tolist() == [
        [[0, 0], [8, 0], [8, 0]],
        [[0, 8], [0, 0], [0, 0]],
    ]


def _lossy_rows(*demands):
    return FIT.run(
        prepared(triangle(), *demands), outputs=ng.Outputs(edge_flows=True), workers=1
    )


def test_ordinary_row_in_a_lossy_mesh_batch_keeps_its_exclusion():
    # Both claims share priority 0. Only the ordinary row has to detour.
    mesh = ng.Mesh("m", 1, ng.CentralizedTE("optimized"), admission="none")
    sp = replace(SP, admission="none")
    answer = _lossy_rows(
        Demand("m", 4, AC, mesh),
        Demand("o", 4, AC, sp, exclude=EXCLUDE_L),
    )
    assert answer.delivered.tolist() == [[4, 4]]
    assert answer.outputs.edge_flows.links[0].tolist() == [
        [[4, 0], [0, 0], [0, 0]],
        [[0, 0], [4, 0], [4, 0]],
    ]


def test_lossy_policies_with_equal_nodes_keep_distinct_direction_masks():
    sp = replace(SP, admission="none")
    answer = _lossy_rows(
        Demand("d1", 4, AC, sp, exclude=ng.Elements(edges=(L,))),
        Demand("d2", 4, AC, sp, exclude=ng.Elements(edges=(AB,))),
    )
    assert answer.delivered.tolist() == [[4, 4]]
    assert answer.outputs.edge_flows.links[0].tolist() == [
        [[0, 0], [4, 0], [4, 0]],
        [[4, 0], [0, 0], [0, 0]],
    ]


def test_lossy_policies_with_equal_nodes_keep_distinct_direction_masks_reversed():
    # Reverse which exclusion the cache sees first.
    sp = replace(SP, admission="none")
    answer = _lossy_rows(
        Demand("d1", 4, AC, sp, exclude=ng.Elements(edges=(AB,))),
        Demand("d2", 4, AC, sp, exclude=ng.Elements(edges=(L,))),
    )
    assert answer.delivered.tolist() == [[4, 4]]
    assert answer.outputs.edge_flows.links[0].tolist() == [
        [[4, 0], [0, 0], [0, 0]],
        [[0, 0], [4, 0], [4, 0]],
    ]


@pytest.mark.parametrize("admission", ["controlled", "none"])
@pytest.mark.parametrize("preference", ["plain", "marked", "prefix"])
def test_shortest_paths_keep_distinct_edge_masks_and_costs(admission, preference):
    # L costs 1 and A-B-C costs 2. Equal ends must not share a search result
    # across different exclusions. A mark on the detour never reopens L.
    case = {
        "plain": ng.Case(),
        "marked": ng.Case(last_resort=ng.Elements(edges=(AB,))),
        "prefix": ng.Case(prefix_metrics={2: 5}),
    }[preference]
    policy = ng.ForwardingModel(
        ng.ShortestPaths("weighted", edge_weights="w"),
        admission=admission,
        weights={"w": ((L, 7), (AB, 1), (ng.DirectedLink(2, 1), 1))},
    )
    p = prepared(
        triangle(),
        Demand("detour", 4, AC, policy, exclude=ng.Elements(edges=(L,))),
        Demand("direct", 4, AC, policy),
    )
    result = FIT.run(
        p, cases=(case,), outputs=ng.Outputs(edge_flows=True, cost_distribution=True)
    )
    assert result.delivered.tolist() == [[4, 4]]
    assert result.outputs.edge_flows.links[0].tolist() == [
        [[0, 0], [4, 0], [4, 0]],
        [[4, 0], [0, 0], [0, 0]],
    ]
    assert [
        [(b.cost, b.delivered_units) for b in cell.bins]
        for cell in result.outputs.cost_distribution[0]
    ] == [[(2, 4)], [(1, 4)]]


def test_case_and_transit_intersect_with_demand_exclusions():
    # A-D is down in the case. A-X-D is barred by transit, A-Y-D by the
    # demand. Only the longest path A-Z-D survives all three restrictions.
    net = Network(
        ("A", "X", "Y", "Z", "D"),
        (0, 0, 1, 0, 2, 0, 3),
        (4, 1, 4, 2, 4, 3, 4),
        (10,) * 7,
        (1, 1, 1, 1, 2, 1, 3),
        routing_domains=(RoutingDomain((1,)),),
    )
    demand = Demand("bulk", 8, ng.Flow((0,), (4,)), SP, exclude=ng.Elements(nodes=(2,)))
    p = prepared(net, demand)
    result = FIT.run(
        p,
        cases=(ng.Case(links=(0,)), ng.Case(links=(0, 5)), ng.Case(nodes=(0,))),
        outputs=ng.Outputs(loads=True),
    )
    assert result.delivered.tolist() == [[8], [0], [0]]
    assert result.outputs.loads[0, :, 0].tolist() == [0, 0, 0, 0, 0, 8, 8]
    assert result.termination[1, 0] == ng.Termination.NO_ROUTE
    assert not result.failed.any()


def _shortest(allocation, admission="controlled", *, multipath=True):
    return ng.ForwardingModel(
        ng.ShortestPaths(allocation, multipath=multipath), admission=admission
    )


@pytest.mark.parametrize(
    "policy",
    (
        _shortest("equal"),
        _shortest("equal", "none"),
        _shortest("weighted"),
        _shortest("weighted", "none"),
        _shortest("optimized"),
        _shortest("equal", multipath=False),
        _shortest("equal", "none", multipath=False),
        ng.ForwardingModel(ng.CentralizedTE("optimized")),
        ng.Mesh("m", 1, ng.CentralizedTE("optimized")),
        ng.Mesh("m", 1, ng.CentralizedTE("optimized"), admission="none"),
        ng.Mesh("m", 1, ng.DistributedTE()),
        ng.Mesh("m", 1, ng.DistributedTE(), admission="none"),
    ),
    ids=(
        "equal",
        "equal-none",
        "weighted",
        "weighted-none",
        "optimized",
        "single",
        "single-none",
        "direct-te",
        "mesh-te",
        "mesh-te-none",
        "mesh-distributed",
        "mesh-distributed-none",
    ),
)
def test_no_permitted_path_for_each_computed_routing(policy):
    net = one_link(10)
    d = Demand("bulk", 8, ng.Flow((0,), (1,)), policy)
    control = FIT.run(prepared(net, d), outputs=ng.Outputs(loads=True))
    assert control.delivered.tolist() == [[8]]
    assert control.outputs.loads.tolist() == [[[8, 0]]]
    answer = FIT.run(
        prepared(net, replace(d, exclude=EXCLUDE_L)), outputs=ng.Outputs(loads=True)
    )
    assert answer.requested.tolist() == [[8]]
    assert answer.delivered.tolist() == [[0]]
    assert answer.edge_drops.tolist() == [[0]]
    assert answer.outputs.loads.tolist() == [[[0, 0]]]
    assert not answer.failed.any()
    if policy.admission == "controlled":
        assert answer.admitted.tolist() == [[0]]
        assert answer.termination[0, 0] == ng.Termination.NO_ROUTE
        assert answer.source_drops.tolist() == [[0]]
    else:
        assert answer.admitted.tolist() == [[8]]
        assert answer.source_drops.tolist() == [[8]]


@pytest.mark.parametrize("admission", ["controlled", "none"])
def test_mesh_sharing_intersects_all_claims_but_separate_sets_do_not(admission):
    mesh = ng.Mesh("together", 1, ng.CentralizedTE("optimized"), admission=admission)
    user = Demand("user", 6, AC, mesh)
    bulk = Demand("bulk", 8, AC, mesh, exclude=EXCLUDE_L)
    outputs = ng.Outputs(loads=True)
    together = FIT.run(prepared(triangle(), user, bulk), outputs=outputs)
    distinct = FIT.run(
        prepared(
            triangle(), user, replace(bulk, forwarding=replace(mesh, name="bulk-only"))
        ),
        outputs=outputs,
    )
    assert together.delivered.tolist() == [[4, 6]]
    assert together.outputs.loads[0, :, 0].tolist() == [0, 10, 10]
    assert distinct.delivered.tolist() == [[6, 8]]
    assert distinct.outputs.loads[0, :, 0].tolist() == [6, 8, 8]
    neither = FIT.run(
        prepared(triangle(), replace(user, exclude=ng.Elements(edges=(AB,))), bulk),
        outputs=outputs,
    )
    assert neither.delivered.tolist() == [[0, 0]]
    assert neither.outputs.loads.tolist() == [[[0, 0], [0, 0], [0, 0]]]


@pytest.mark.parametrize("admission", ["controlled", "none"])
def test_pooled_mesh_keeps_physical_direction_exclusions_on_augmented_graph(admission):
    # Two equal shares use A-T and B-X-T. The direct wire from B is excluded
    # only in that direction, even after its changed metric reorders edges.
    net = Network(
        ("A", "B", "X", "T"), (0, 1, 1, 2), (3, 3, 2, 3), (6, 8, 8, 8), (1,) * 4
    )
    mesh = ng.Mesh("pool", 2, ng.CentralizedTE("optimized"), admission=admission)
    demand = Demand(
        "bulk",
        8,
        ng.Flow((0, 1), (3,)),
        mesh,
        exclude=ng.Elements(edges=(ng.DirectedLink(1, 1),)),
    )
    p = prepared(net, demand)
    outputs = ng.Outputs(residual=True, edge_flows=True)
    placed = FIT.run(
        p,
        cases=(ng.Case(metrics={1: 3}),),
        outputs=replace(outputs, forwarding=True),
    )
    replayed = placed.outputs.forwarding[0]._run(outputs=outputs)
    for result in (placed, replayed):
        assert {edge.source for edge in result.ingress} == {0, 1}
        assert result.delivered.tolist() == [[8]]
        assert result.outputs.edge_flows.links.tolist() == [
            [[[4, 0], [0, 0], [4, 0], [4, 0]]]
        ]
        assert result.outputs.residual.links.tolist() == [
            [[[2, 6], [0, 8], [4, 8], [4, 8]]]
        ]


def _authored(kind, reverse=False):
    ends = (2, 0) if reverse else (0, 2)
    supports = {"direct": (ng.DirectedLink(0, ends[0]),)}
    if kind == "te-support":
        return ng.ForwardingModel(
            ng.CentralizedTE("optimized", support="direct"), supports=supports
        )
    if kind == "mesh-support":
        return ng.Mesh(
            "direct",
            1,
            ng.CentralizedTE("optimized", support="direct"),
            supports=supports,
        )
    if kind == "pinned-dag":
        return ng.ForwardingModel(PinnedDAG("direct"), supports=supports)
    route = {
        "nodes": ng.RouteSpec(nodes=ends),
        "links": ng.RouteSpec(links=(0,), head=ends[0]),
        "route-support": ng.RouteSpec(support="direct", head=ends[0]),
    }[kind]
    return ng.ForwardingModel(
        ng.PinnedRoutes(("direct",)), routes={"direct": route}, supports=supports
    )


@pytest.mark.parametrize(
    "kind",
    ["links", "nodes", "route-support", "pinned-dag", "te-support", "mesh-support"],
)
def test_written_forwarding_checks_hops_before_case_filtering(kind):
    model = _authored(kind)
    node_a = Demand("bulk", 8, AC, model, exclude=ng.Elements(edges=(L,)))
    path = (
        ("support",)
        if kind.endswith("dag") or kind in ("te-support", "mesh-support")
        else ("routes", 0)
    )
    cut = ng.Case(links=(0,))
    with pytest.raises(
        ng.InputError, match="traverses excluded direction 0 from A"
    ) as error:
        FIT.run(prepared(triangle(), node_a), cases=(cut,))
    assert error.value.path == ("demands", "r", 0, "forwarding", "routing", *path)
    assert error.value.value == "direct"
    # Excluding an unused node permits the operand. If L is then down there
    # is no alternate authored hop, although the physical detour still works.
    safe = replace(node_a, exclude=ng.Elements(nodes=(1,)))
    control = FIT.run(prepared(triangle(), safe), cases=(ng.Case(), cut))
    assert control.delivered.tolist() == [[8], [0]]
    assert control.admitted[1, 0] == 0
    assert control.termination[1, 0] == ng.Termination.NO_ROUTE
    reverse = replace(
        node_a, flows=ng.Flow((2,), (0,)), forwarding=_authored(kind, reverse=True)
    )
    answer = FIT.run(prepared(triangle(), reverse), outputs=ng.Outputs(loads=True))
    assert answer.outputs.loads.tolist() == [[[0, 8], [0, 0], [0, 0]]]


@pytest.mark.parametrize(
    ("exclude", "element"),
    [(ng.Elements(nodes=(1,)), "router 'B'"), (ng.Elements(links=(1,)), "link 1")],
    ids=("node", "whole-link"),
)
def test_written_hop_through_excluded_element_names_the_operand(exclude, element):
    model = ng.ForwardingModel(
        ng.PinnedRoutes(("via",)), routes={"via": ng.RouteSpec(nodes=(0, 1, 2))}
    )
    d = Demand("bulk", 8, AC, model)
    assert FIT.run(prepared(triangle(), d)).delivered.tolist() == [[8]]
    with pytest.raises(ng.InputError) as error:
        prepared(triangle(), replace(d, exclude=exclude))
    assert error.value.path == ("demands", "r", 0, "forwarding", "routing", "routes", 0)
    assert error.value.reason == f"route 'via' traverses excluded {element}"


@pytest.mark.parametrize(
    "node,kind", [(0, "source"), (1, "pooled"), (2, "destination")]
)
def test_excluded_physical_ends_are_refused_even_at_zero_offer(node, kind):
    flow, policy = AC, SP
    if kind == "pooled":
        flow = ng.Flow((0, 1), (2,))
        policy = ng.Mesh("pool", 1, ng.CentralizedTE("optimized"))
    elif kind == "destination":
        flow = Split((ng.Flow((0,), (1,)), AC))
    d = Demand("zero", 0, flow, policy)
    control = FIT.run(prepared(triangle(), d))
    assert control.delivered.tolist() == ([[0, 0]] if kind == "destination" else [[0]])
    with pytest.raises(
        ng.InputError, match=f"demand 'zero' excludes its own end '{'ABC'[node]}'"
    ) as error:
        prepared(triangle(), replace(d, exclude=ng.Elements(nodes=(node,))))
    assert error.value.path == ("demands", "r", 0, "exclude", "nodes", 0)
    assert error.value.value == node


@pytest.mark.parametrize(
    "exclude,path,message",
    [
        (ng.Elements(nodes=(3,)), ("nodes", 0), "unknown node"),
        (ng.Elements(links=(3,)), ("links", 0), "unknown link"),
        (
            ng.Elements(edges=(ng.DirectedLink(3, 0),)),
            ("edges", 0, "link"),
            "unknown link",
        ),
        (
            ng.Elements(edges=(ng.DirectedLink(0, 1),)),
            ("edges", 0, "from_"),
            "not an end",
        ),
        (
            ng.Elements(nodes=(ng.PoolHead(0),)),
            ("nodes", 0),
            "not synthetic pool elements",
        ),
        (
            ng.Elements(edges=(ng.SyntheticIngress(0, 0),)),
            ("edges", 0),
            "not synthetic pool elements",
        ),
    ],
)
def test_exclusions_check_physical_references(exclude, path, message):
    d = Demand("bulk", 8, AC, SP, exclude=exclude)
    with pytest.raises(ng.InputError, match=message) as error:
        prepared(triangle(), d)
    assert error.value.path == ("demands", "r", 0, "exclude", *path)
    assert FIT.run(
        prepared(triangle(), replace(d, exclude=EXCLUDE_L))
    ).delivered.tolist() == [[8]]


def test_exclusions_snapshot_and_require_elements():
    links = [0]
    d = Demand("bulk", 8, AC, SP, exclude=ng.Elements(links=links))
    links.clear()
    result = FIT.run(prepared(triangle(), d), outputs=ng.Outputs(loads=True))
    assert result.outputs.loads.tolist() == [[[0, 0], [8, 0], [8, 0]]]
    with pytest.raises(ng.InputTypeError, match="expected Elements") as error:
        replace(d, exclude=None)
    assert error.value.path == ("exclude",)


def test_wcmp_refuses_exclusions_only_on_the_controlled_demand():
    wcmp = ng.ForwardingModel(ng.WCMPController("next_hop", (0, 1), (2,)))
    a = Demand("controller", 4, AC, wcmp)
    b = Demand("bulk", 4, AC, SP, priority=1, exclude=EXCLUDE_L)
    control = FIT.run(prepared(triangle(), a, b), outputs=ng.Outputs(edge_flows=True))
    assert control.delivered.tolist() == [[4, 4]]
    assert control.outputs.edge_flows.links[0, 1, :, 0].tolist() == [0, 4, 4]
    with pytest.raises(
        ng.InputError, match="WCMPController does not support demand exclusions"
    ) as error:
        prepared(triangle(), replace(a, exclude=EXCLUDE_L), b)
    assert error.value.path == ("demands", "r", 0, "exclude")


@pytest.mark.parametrize("offer,residual,boundary", [(8, 2, ()), (12, 0, (AB,))])
def test_installation_preserves_edge_ids_for_replay_readings(offer, residual, boundary):
    p = prepared(
        triangle(), Demand("bulk", offer, AC, SP, exclude=ng.Elements(edges=(L,)))
    )
    outputs = ng.Outputs(residual=True, saturated_boundary_edges=True, edge_flows=True)
    for case in (ng.Case(), ng.Case(metrics={1: 3})):
        installed = FIT.run(
            p, cases=(case,), outputs=replace(outputs, forwarding=True), workers=1
        )
        (forwarding,) = installed.outputs.forwarding
        for result in (installed, forwarding._run(outputs=outputs, workers=1)):
            assert result.delivered.tolist() == [[min(offer, 10)]]
            assert result.outputs.edge_flows.links[0, 0, :, 0].tolist() == [
                0,
                min(offer, 10),
                min(offer, 10),
            ]
            assert result.outputs.residual.links[0, 0].tolist() == [
                [0, 10],
                [residual, 10],
                [residual, 10],
            ]
            assert result.outputs.saturated_boundary_edges[0, 0] == boundary


@pytest.mark.parametrize(
    "admission, admitted, unassigned", [("controlled", 0, 0), ("none", 8, 8)]
)
def test_replay_preserves_install_time_no_route(admission, admitted, unassigned):
    d = Demand(
        "bulk", 8, ng.Flow((0,), (1,)), _shortest("equal", admission), exclude=EXCLUDE_L
    )
    placed = FIT.run(
        prepared(one_link(10), d),
        outputs=ng.Outputs(forwarding=True, drops_by_edge=True),
    )
    replay = placed.outputs.forwarding[0]._run(outputs=ng.Outputs(drops_by_edge=True))
    assert placed.requested.tolist() == [[8]]
    assert replay.requested.tolist() == [[admitted]]
    for result in (placed, replay):
        assert result.reference.tolist() == [8]
        assert result.admitted.tolist() == [[admitted]]
        assert result.termination[0, 0] == ng.Termination.NO_ROUTE
        assert result.source_drops.tolist() == [[unassigned]]
        assert result.delivered.tolist() == [[0]]
        assert result.outputs.drops_by_edge[0, 0] == ()
        assert 8 - result.admitted[0, 0] + result.source_drops[0, 0] == 8


def test_replay_keeps_capacity_loss_when_installed_link_breaks():
    d = Demand("bulk", 8, ng.Flow((0,), (1,)), SP)
    placed = FIT.run(prepared(one_link(3), d), outputs=ng.Outputs(forwarding=True))
    result = placed.outputs.forwarding[0]._run(
        cases=(ng.Case(), ng.Case(links=(0,))),
        outputs=ng.Outputs(drops_by_edge=True),
        workers=2,
    )
    assert placed.delivered.tolist() == [[3]]
    assert result.reference.tolist() == [8]
    assert result.requested.tolist() == [[3], [3]]
    assert result.admitted.tolist() == [[3], [3]]
    assert result.termination.tolist() == [
        [ng.Termination.EXHAUSTED],
        [ng.Termination.EXHAUSTED],
    ]
    assert result.delivered.tolist() == [[3], [0]]
    assert result.source_drops.tolist() == [[0], [0]]
    assert result.outputs.drops_by_edge[:, 0].tolist() == [(), (ng.EdgeAmount(L, 3),)]


@pytest.mark.parametrize(
    "admission, transited",
    [("controlled", True), ("none", True), ("controlled", False)],
)
def test_model_answers_keep_install_time_loss_cause(admission, transited):
    if transited:
        links = {
            "AX": {"ends": ["A", "X"], "capacity": 10},
            "XC": {"ends": ["X", "C"], "capacity": 10},
        }
        domains = {
            "ends": {"nodes": ["A", "C"]},
            "middle": {"nodes": "X", "transit": False},
        }
        nodes = ("A", "C", "X")
    else:
        links = {"L": {"ends": ["A", "C"], "capacity": 3}}
        domains = {"ends": {"nodes": "**"}}
        nodes = ("A", "C")
    domains["ends"]["forwarding"] = {
        "routing": "shortest_paths",
        "admission": admission,
    }
    snapshot = {"type": "placement", "demands": "**"}
    replay = {**snapshot, "forwarding": {"from": "snapshot"}}
    doc = {
        "units": {"resolution": 1},
        "network": {"nodes": dict.fromkeys(nodes, {}), "links": links},
        "domains": domains,
        "demands": {"bulk": {"source": "A", "destination": "C", "rate": 8}},
        "questions": {"snapshot": snapshot, "replay": replay},
    }
    if not transited:
        doc["failures"] = {"cut": {"links": "L"}}
        replay["failures"] = ["cut"]
    model = build_model(doc)
    for question in ("snapshot", "replay"):
        request = ask(model, question)
        j = list(model.demands.address(request.demands.rows)).index("bulk")
        (study,) = attach(model, request, frontend.run(request, workers=1)).studies
        expected = [(8, 0, 8, 0, 0)] if transited else [(8, 3, 0, 5, 0)]
        if question == "replay" and not transited:
            expected.append((8, 0, 3, 5, 0))
        readings = "offered", "delivered", "lost_path", "lost_capacity", "excused"
        assert [
            tuple(study.value(reading, case)[j] for reading in readings)
            for case in range(len(study.cases.causes))
        ] == expected
