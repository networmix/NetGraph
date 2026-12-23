"""Case routing prefers clean paths without removing the last-resort links."""

import pytest

import ngraph as ng
from ngraph.analysis.capacity import CapacityQuery, _run_capacity
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network, RoutingDomain
from ngraph.model.demand import Demand, Split, Unplaced
from tests.prepared import prepare as ng_prepare
from tests.prepared import run_scale


def _placement(names, links, flows, cases, routing=None, *, costs=False):
    a, b, capacity, metric = zip(*links, strict=True)
    network = Network(names, a, b, capacity, metric)
    forwarding = (
        routing
        if isinstance(routing, ng.Mesh)
        else ng.ForwardingModel(routing or ng.ShortestPaths())
    )
    demands = tuple(
        Demand(
            name,
            rate,
            ng.Flow((source,), target if isinstance(target, tuple) else (target,)),
            forwarding,
        )
        for name, source, target, rate in flows
    )
    prepared = ng_prepare(network, demands={"d": demands}, units=UnitsSettings(1))
    return PlacementQuery("d").run(
        prepared,
        cases=cases,
        workers=1,
        outputs=ng.Outputs(loads=True, forwarding=True, cost_distribution=costs),
    )


def test_last_resort_and_replaced_metric_choose_installed_next_hops():
    cases = (
        ng.Case(),
        ng.Case(metrics={0: 16_777_214}),
        ng.Case(last_resort=ng.Elements(links=(0,))),
        ng.Case(links=(1,), last_resort=ng.Elements(links=(0,))),
    )
    result = _placement(
        ("A", "B", "C"),
        ((0, 1, 10, 1), (0, 2, 10, 1), (2, 1, 10, 1)),
        (("d", 0, 1, 8),),
        cases,
    )
    expected = [
        [[8, 0], [0, 0], [0, 0]],
        [[0, 0], [8, 0], [8, 0]],
        [[0, 0], [8, 0], [8, 0]],
        [[8, 0], [0, 0], [0, 0]],
    ]
    assert result.outputs.loads.tolist() == expected
    assert result.delivered.tolist() == [[8], [8], [8], [8]]
    for installed, case, loads in zip(
        result.outputs.forwarding, cases, expected, strict=True
    ):
        assert installed.case == case
        assert installed._run(
            outputs=ng.Outputs(loads=True)
        ).outputs.loads.tolist() == [loads]
    with pytest.raises(
        ng.InputError, match="an installed forwarding does not route again"
    ) as error:
        result.outputs.forwarding[2]._run(cases=(cases[2],))
    assert error.value.path == ("cases", 0, "last_resort")


def test_last_resort_uses_each_routers_own_continuation():
    result = _placement(
        ("S", "X", "T"),
        ((0, 1, 10, 1), (1, 2, 10, 1), (1, 2, 10, 20), (0, 2, 10, 5)),
        (("s", 0, 2, 3), ("x", 1, 2, 2)),
        (ng.Case(last_resort=ng.Elements(links=(0, 1, 3))),),
        costs=True,
    )
    assert result.delivered.tolist() == [[3, 2]]
    assert result.outputs.loads.tolist() == [[[3, 0], [0, 0], [5, 0], [0, 0]]]
    assert [
        [(item.cost, item.delivered_units) for item in report.bins]
        for report in result.outputs.cost_distribution[0]
    ] == [[(21, 3)], [(20, 2)]]
    assert result.outputs.forwarding[0]._run(
        outputs=ng.Outputs(loads=True)
    ).outputs.loads.tolist() == [[[3, 0], [0, 0], [5, 0], [0, 0]]]


def test_last_resort_preserves_single_path_bottleneck_threshold():
    cases = (
        ng.Case(),
        ng.Case(last_resort=ng.Elements(edges=(ng.DirectedLink(1, 3),))),
        ng.Case(last_resort=ng.Elements(edges=(ng.DirectedLink(1, 1),))),
    )
    result = _placement(
        ("S", "X", "Y", "T"),
        ((0, 1, 10, 1), (1, 3, 20, 2), (1, 2, 100, 1), (2, 3, 100, 1)),
        (("d", 0, 3, 8),),
        cases,
        ng.ShortestPaths(multipath=False, tie_break="higher_capacity"),
    )
    short = [[8, 0], [8, 0], [0, 0], [0, 0]]
    wide = [[8, 0], [0, 0], [8, 0], [8, 0]]
    assert result.outputs.loads.tolist() == [short, short, wide]


def test_last_resort_collapses_parallel_links_by_capacity_on_a_single_path():
    cases = (
        ng.Case(),
        ng.Case(last_resort=ng.Elements(edges=(ng.DirectedLink(1, 2),))),
    )
    result = _placement(
        ("S", "X", "T"),
        ((0, 1, 10, 1), (1, 2, 20, 1), (1, 2, 30, 1)),
        (("d", 0, 2, 8),),
        cases,
        ng.ShortestPaths(
            multipath=False, parallel_edges=False, tie_break="higher_capacity"
        ),
    )
    assert result.outputs.loads.tolist() == [[[8, 0], [0, 0], [8, 0]]] * 2


def test_te_last_resort_keeps_admission_then_avoids_the_mark():
    result = _placement(
        ("S", "T"),
        ((0, 1, 10, 1), (0, 1, 4, 2)),
        (("d", 0, 1, 8),),
        (
            ng.Case(),
            ng.Case(links=(0,)),
            ng.Case(last_resort=ng.Elements(edges=(ng.DirectedLink(0, 0),))),
        ),
        ng.CentralizedTE("optimized"),
    )
    assert result.delivered.tolist() == [[8], [4], [8]]
    assert result.outputs.loads.tolist() == [
        [[8, 0], [0, 0]],
        [[0, 0], [4, 0]],
        [[4, 0], [4, 0]],
    ]


def test_transit_only_can_mark_sending_directions():
    result = _placement(
        ("A", "B", "C"),
        ((0, 1, 10, 1), (1, 2, 10, 1), (0, 2, 10, 5)),
        (("d", 0, 2, 8),),
        (
            ng.Case(),
            ng.Case(metrics={ng.DirectedLink(0, 1): 11, ng.DirectedLink(1, 1): 11}),
            ng.Case(
                last_resort=ng.Elements(
                    edges=(ng.DirectedLink(0, 1), ng.DirectedLink(1, 1))
                )
            ),
        ),
    )
    assert result.outputs.loads.tolist() == [
        [[8, 0], [8, 0], [0, 0]],
        [[0, 0], [0, 0], [8, 0]],
        [[0, 0], [0, 0], [8, 0]],
    ]


def test_address_only_mark_does_not_change_transit():
    result = _placement(
        ("A", "B", "C"),
        ((0, 1, 10, 1), (1, 2, 10, 1), (0, 2, 10, 5)),
        (("d", 0, 2, 8),),
        (ng.Case(last_resort=ng.Elements(nodes=(1,))),),
    )
    assert result.outputs.loads.tolist() == [[[8, 0], [8, 0], [0, 0]]]


@pytest.mark.parametrize(
    "routing", [ng.ShortestPaths(), ng.ShortestPaths(allocation="weighted")]
)
def test_prefix_preference_changes_the_destination_pool(routing):
    toward_b = ng.DirectedLink(0, 1)
    cases = (
        ng.Case(),
        ng.Case(metrics={toward_b: 11}, prefix_metrics={1: 10}),
        ng.Case(last_resort=ng.Elements(nodes=(1,))),
        ng.Case(links=(1,), last_resort=ng.Elements(nodes=(1,))),
    )
    result = _placement(
        ("A", "B", "C"),
        ((0, 1, 10, 1), (0, 2, 10, 1)),
        (("pool", 0, (1, 2), 10),),
        cases,
        routing,
        costs=True,
    )
    assert result.delivered.tolist() == [[10], [10], [10], [10]]
    assert result.outputs.loads.tolist() == [
        [[5, 0], [5, 0]],
        [[0, 0], [10, 0]],
        [[0, 0], [10, 0]],
        [[10, 0], [0, 0]],
    ]
    assert [
        [(item.cost, item.delivered_units) for item in report.bins]
        for (report,) in result.outputs.cost_distribution
    ] == [[(1, 10)]] * 4
    with pytest.raises(
        ng.InputError, match="an installed forwarding does not route again"
    ) as error:
        result.outputs.forwarding[1]._run(cases=(ng.Case(prefix_metrics={1: 10}),))
    assert error.value.path == ("cases", 0, "prefix_metrics")


@pytest.mark.parametrize(
    ("source", "target", "costs", "loads"),
    [
        (0, 1, (1, 1), [[8, 0], [0, 0]]),
        (0, 2, (2, 12), [[8, 0], [8, 0]]),
        (1, 2, (1, 11), [[0, 0], [8, 0]]),
    ],
)
def test_prefix_metric_counts_only_at_the_destination(source, target, costs, loads):
    result = _placement(
        ("A", "B", "C"),
        ((0, 1, 10, 1), (1, 2, 10, 1)),
        (("d", source, target, 8),),
        (
            ng.Case(),
            ng.Case(
                metrics={ng.DirectedLink(0, 1): 11, ng.DirectedLink(1, 1): 11},
                prefix_metrics={1: 10},
            ),
        ),
        costs=True,
    )
    assert result.delivered.tolist() == [[8], [8]]
    assert result.outputs.loads.tolist() == [loads, loads]
    assert [
        [(item.cost, item.delivered_units) for item in report.bins]
        for (report,) in result.outputs.cost_distribution
    ] == [[(costs[0], 8)], [(costs[1], 8)]]


def test_prefix_is_separate_from_both_directed_metric_replacements():
    result = _placement(
        ("X", "Y"),
        ((0, 1, 10, 3),),
        (("xy", 0, 1, 8), ("yx", 1, 0, 8)),
        (
            ng.Case(metrics={ng.DirectedLink(0, 0): 23, ng.DirectedLink(0, 1): 13}),
            ng.Case(
                metrics={ng.DirectedLink(0, 0): 23, ng.DirectedLink(0, 1): 13},
                prefix_metrics={0: 10},
            ),
        ),
        costs=True,
    )
    assert result.outputs.loads.tolist() == [[[8, 8]], [[8, 8]]]
    assert [
        [report.bins[0].cost for report in reports]
        for reports in result.outputs.cost_distribution
    ] == [[23, 13], [23, 13]]


def test_prefix_metric_ties_with_different_physical_costs_are_refused():
    cases = (
        ng.Case(),
        ng.Case(prefix_metrics={1: 5}),
        ng.Case(prefix_metrics={1: 10}),
        ng.Case(prefix_metrics={1: 15}),
    )
    args = (
        ("A", "B", "C"),
        ((0, 1, 10, 1), (0, 2, 10, 11)),
        (("d", 0, (1, 2), 10),),
        cases,
    )
    result = _placement(*args)
    assert result.outputs.loads.tolist() == [
        [[10, 0], [0, 0]],
        [[10, 0], [0, 0]],
        [[5, 0], [5, 0]],
        [[0, 0], [10, 0]],
    ]
    with pytest.raises(ng.InputError) as failure:
        _placement(*args, costs=True)
    assert failure.value.path == ("outputs", "cost_distribution")
    assert failure.value.reason == (
        "case 2: demand 'd': shortest-path DAG does not give one actual cost per delivering source"
    )


@pytest.mark.parametrize("scale_search", [False, True])
def test_mixed_cost_refusal_names_the_expanded_leaf_after_priority_reordering(
    scale_search,
):
    net = Network(tuple("ABCDE"), (0, 0, 3), (1, 2, 4), (10, 10, 10), (1, 11, 7))
    flows = Split((ng.Flow((3,), (4,)), ng.Flow((0,), (1, 2))))
    forwarding = ng.ForwardingModel(ng.ShortestPaths())
    demand = Demand("d", 10, flows, forwarding)
    other = Demand("a", 4, ng.Flow((3,), (4,)), forwarding, priority=5)
    prepared = ng_prepare(net, demands={"d": (other, demand)}, units=UnitsSettings(1))
    assert [row.demand for row in prepared.rosters["d"].leaves] == ["d", "d", "a"]
    cases = (ng.Case(), ng.Case(prefix_metrics={1: 10}))
    options = ng.Outputs(cost_distribution=True)
    if scale_search:
        query = MaxScaleQuery("d")
        searched = run_scale(query, prepared, cases=cases, up_to=1)
        assert [row.scale for row in searched] == [1, 1]

        def run():
            return run_scale(
                query,
                prepared,
                cases=cases,
                up_to=1,
                outputs=options,
            )
    else:
        query = PlacementQuery("d")
        healthy = query.run(prepared, cases=cases[:1], outputs=options, workers=1)
        assert [
            [(b.cost, b.delivered_units) for b in report.bins]
            for report in healthy.outputs.cost_distribution[0]
        ] == [[(7, 5)], [(1, 5)], [(7, 4)]]
        assert query.run(prepared, cases=cases, workers=1).delivered.tolist() == [
            [5, 5, 4],
            [5, 5, 4],
        ]

        def run():
            return query.run(prepared, cases=cases, outputs=options, workers=1)

    with pytest.raises(ng.InputError) as failure:
        run()
    assert failure.value.path == ("outputs", "cost_distribution")
    assert failure.value.reason == (
        "case 1: demand 'd[1]': shortest-path DAG does not give one actual cost per delivering source"
    )


def test_mixed_cost_refusal_skips_unplaced_leaves_in_the_expansion_index():
    net = Network(tuple("ABCDE"), (0, 0, 3), (1, 2, 4), (10, 10, 10), (1, 11, 7))
    flows = Split((Unplaced("outside"), ng.Flow((3,), (4,)), ng.Flow((0,), (1, 2))))
    demand = Demand("d", 12, flows, ng.ForwardingModel(ng.ShortestPaths()))
    prepared = ng_prepare(net, demands={"d": (demand,)}, units=UnitsSettings(1))
    query = PlacementQuery("d")
    cases = (ng.Case(prefix_metrics={1: 10}),)
    plain = query.run(prepared, cases=cases, workers=1)
    assert [row.branch for row in plain.rows] == [(1,), (2,)]
    assert plain.delivered.tolist() == [[4, 4]]
    with pytest.raises(ng.InputError) as failure:
        query.run(
            prepared, cases=cases, workers=1, outputs=ng.Outputs(cost_distribution=True)
        )
    assert failure.value.reason == (
        "case 0: demand 'd[1]': shortest-path DAG does not give one actual cost per delivering source"
    )


def test_soft_drained_sources_keep_their_route_choice():
    result = _placement(
        ("B", "C", "X"),
        ((0, 1, 10, 1), (0, 2, 10, 1), (2, 1, 10, 1)),
        (("from-b", 0, 1, 8),),
        (
            ng.Case(),
            ng.Case(
                metrics={ng.DirectedLink(0, 0): 11, ng.DirectedLink(1, 0): 11},
                prefix_metrics={0: 10},
            ),
        ),
    )
    assert result.outputs.loads.tolist() == [[[8, 0], [0, 0], [0, 0]]] * 2


@pytest.mark.parametrize(
    "routing",
    [
        ng.Mesh("m", 1, ng.DistributedTE()),
        ng.Mesh("m", 1, ng.CentralizedTE("optimized")),
    ],
)
def test_te_mesh_ignores_prefix_metric_but_pays_for_transit(routing):
    result = _placement(
        ("A", "B", "C"),
        ((0, 1, 20, 1), (1, 2, 10, 1)),
        (("end", 0, 1, 8), ("transit", 0, 2, 8)),
        (
            ng.Case(),
            ng.Case(
                metrics={ng.DirectedLink(0, 1): 11, ng.DirectedLink(1, 1): 11},
                prefix_metrics={1: 10},
            ),
        ),
        routing,
    )
    assert result.delivered.tolist() == [[8, 8], [8, 8]]
    for installed, transit_cost in zip(result.outputs.forwarding, (2, 12), strict=True):
        end, transit = installed.programs
        assert end.tunnels[0].hops == (ng.DirectedLink(0, 0),)
        assert end.tunnels[0].path_cost == 1
        assert transit.tunnels[0].hops == (ng.DirectedLink(0, 0), ng.DirectedLink(1, 1))
        assert transit.tunnels[0].path_cost == transit_cost


@pytest.mark.parametrize(
    "routing",
    [
        ng.Mesh("m", 1, ng.DistributedTE()),
        ng.Mesh("m", 1, ng.CentralizedTE("optimized")),
        ng.CentralizedTE("optimized"),
        ng.ShortestPaths(allocation="optimized"),
    ],
)
def test_te_pooled_tails_ignore_prefix_metric_but_honor_address_mark(routing):
    result = _placement(
        ("A", "B", "C"),
        ((0, 1, 10, 1), (0, 2, 10, 2)),
        (("pool", 0, (1, 2), 8),),
        (
            ng.Case(),
            ng.Case(metrics={ng.DirectedLink(0, 1): 11}, prefix_metrics={1: 10}),
            ng.Case(last_resort=ng.Elements(nodes=(1,))),
        ),
        routing,
    )
    assert result.delivered.tolist() == [[8], [8], [8]]
    assert result.outputs.loads.tolist() == [
        [[8, 0], [0, 0]],
        [[8, 0], [0, 0]],
        [[0, 0], [8, 0]],
    ]


@pytest.mark.parametrize(
    ("routing", "chosen", "cost"),
    [(ng.ShortestPaths(), 1, 2), (ng.ShortestPaths(allocation="optimized"), 0, 1)],
)
def test_capacity_prices_prefix_only_for_hop_by_hop_shortest_paths(
    routing, chosen, cost
):
    net = Network(("A", "B", "C"), (0, 0), (1, 2), (10, 10), (1, 2))
    prep = ng_prepare(net, units=UnitsSettings(1))
    query = CapacityQuery(
        (ng.Flow((0,), (1, 2)),),
        ng.ForwardingModel(routing),
        offer=8,
    )
    result = query.run(
        prep,
        workers=1,
        cases=(ng.Case(prefix_metrics={1: 10}),),
        outputs=ng.Outputs(edge_flows=True, cost_distribution=True),
    )
    assert result.delivered.tolist() == [[8]]
    loads = [0, 0]
    loads[chosen] = 8
    assert result.outputs.edge_flows.links[0, 0, :, 0].tolist() == loads
    assert [
        (b.cost, b.delivered_units) for b in result.outputs.cost_distribution[0, 0].bins
    ] == [(cost, 8)]


def test_te_accepts_overflow_to_a_marked_tail_when_clear_capacity_is_short():
    cases = (
        ng.Case(),
        ng.Case(last_resort=ng.Elements(nodes=(1,))),
    )
    links = ((0, 1, 10, 1), (0, 2, 6, 2))
    flows = (("d", 0, (1, 2), 10),)
    te = _placement(("A", "B", "C"), links, flows, cases, ng.CentralizedTE("optimized"))
    assert te.delivered.tolist() == [[10], [10]]
    assert te.outputs.loads.tolist() == [[[10, 0], [0, 0]], [[4, 0], [6, 0]]]

    hop = _placement(("A", "B", "C"), links, flows, cases)
    assert hop.delivered.tolist() == [[10], [6]]
    assert hop.outputs.loads.tolist() == [[[10, 0], [0, 0]], [[0, 0], [6, 0]]]


@pytest.mark.parametrize(
    "routing",
    [
        ng.ShortestPaths(),
        ng.CentralizedTE("optimized"),
        ng.Mesh("m", 1, ng.DistributedTE()),
    ],
)
@pytest.mark.parametrize("second_direction_mark", [False, True])
def test_te_and_shortest_paths_rank_address_and_direction_marks_differently(
    routing, second_direction_mark
):
    directions = (ng.DirectedLink(2, 3),)
    if second_direction_mark:
        directions += (ng.DirectedLink(1, 0),)
    result = _placement(
        ("A", "B", "C", "D"),
        ((0, 1, 10, 10), (0, 3, 10, 2), (3, 2, 10, 2)),
        (("pool", 0, (1, 2), 8),),
        (ng.Case(last_resort=ng.Elements(nodes=(1,), edges=directions)),),
        routing,
    )
    assert result.delivered.tolist() == [[8]]
    via_b = second_direction_mark and not isinstance(routing, ng.ShortestPaths)
    expected = [[8, 0], [0, 0], [0, 0]] if via_b else [[0, 0], [8, 0], [8, 0]]
    assert result.outputs.loads.tolist() == [expected]


@pytest.mark.parametrize(
    "routing", [ng.CentralizedTE("optimized"), ng.Mesh("m", 1, ng.DistributedTE())]
)
def test_directions_choose_between_two_clear_tails(routing):
    result = _placement(
        ("A", "B", "C", "D", "E"),
        ((0, 1, 10, 1), (0, 3, 10, 2), (3, 2, 10, 2), (0, 4, 10, 5)),
        (("pool", 0, (1, 2, 4), 8),),
        (ng.Case(last_resort=ng.Elements(nodes=(1,), edges=(ng.DirectedLink(2, 3),))),),
        routing,
    )
    assert result.delivered.tolist() == [[8]]
    assert result.outputs.loads.tolist() == [[[0, 0], [0, 0], [0, 0], [8, 0]]]


@pytest.mark.parametrize(
    "routing", [ng.CentralizedTE("optimized"), ng.Mesh("m", 1, ng.DistributedTE())]
)
def test_te_admits_over_both_tails_and_replays_one_installed_program(routing):
    result = _placement(
        ("A", "B", "C", "X"),
        ((0, 3, 8, 1), (3, 1, 10, 1), (3, 2, 6, 2)),
        (("pool", 0, (1, 2), 10),),
        (ng.Case(last_resort=ng.Elements(nodes=(1,))),),
        routing,
        costs=True,
    )
    assert result.admitted.tolist() == result.delivered.tolist() == [[8]]
    assert result.outputs.loads.tolist() == [[[8, 0], [2, 0], [6, 0]]]
    (costs,) = result.outputs.cost_distribution[0]
    assert [(item.cost, item.delivered_units) for item in costs.bins] == [
        (2, 2),
        (3, 6),
    ]
    (installed,) = result.outputs.forwarding
    (program,) = installed.programs
    by_entry = {entry.entry_id: entry.destination for entry in program.tunnels}
    assert sorted(by_entry.values()) == [1, 2]
    (same, drop) = (
        installed._run(
            cases=(case,),
            outputs=ng.Outputs(loads=True, by_source=True, by_tunnel=True),
            workers=1,
        )
        for case in (ng.Case(), ng.Case(capacities={2: 0}))
    )
    assert same.requested.tolist() == drop.requested.tolist() == [[8]]
    assert same.delivered.tolist() == [[8]]
    assert same.outputs.loads.tolist() == [[[8, 0], [2, 0], [6, 0]]]
    assert drop.delivered.tolist() == [[2]]
    assert drop.outputs.loads.tolist() == [[[8, 0], [2, 0], [0, 0]]]
    assert {
        by_entry[entry.entry_id]: entry.delivered
        for entry in drop.outputs.by_tunnel[0, 0]
    } == {1: 2, 2: 0}
    (source,) = drop.outputs.by_source[0, 0]
    assert (source.admitted, source.delivered, source.edge_drops) == (8, 2, 6)


@pytest.mark.parametrize(
    "routing", [ng.CentralizedTE("optimized"), ng.Mesh("m", 1, ng.DistributedTE())]
)
def test_te_capacity_reports_one_solve_with_residual_capacity(routing):
    net = Network(("A", "B", "C", "X"), (0, 3, 3), (3, 1, 2), (8, 10, 6), (1, 1, 2))
    prep = ng_prepare(net, units=UnitsSettings(1))
    query = CapacityQuery(
        (ng.Flow((0,), (1, 2)),),
        routing if isinstance(routing, ng.Mesh) else ng.ForwardingModel(routing),
        offer=10,
        design_demand=8 if isinstance(routing, ng.Mesh) else None,
    )
    plan = ng.Case(last_resort=ng.Elements(nodes=(1,)))
    result = query.run(
        prep,
        workers=1,
        cases=(plan,),
        outputs=ng.Outputs(
            edge_flows=True,
            residual=True,
            min_cut=True,
            cost_distribution=True,
            forwarding=True,
        ),
    )
    assert result.requested.tolist() == [[10]]
    assert result.admitted.tolist() == result.delivered.tolist() == [[8]]
    assert result.outputs.edge_flows.links[0, 0, :, 0].tolist() == [8, 2, 6]
    assert result.outputs.residual.links[0, 0, :, 0].tolist() == [0, 8, 0]
    cut = (
        ng.Unavailable("inapplicable")
        if isinstance(routing, ng.Mesh)
        else (ng.DirectedLink(0, 0),)
    )
    assert result.outputs.min_cut[0, 0] == cut
    _assert_tail_costs(result.outputs.cost_distribution[0, 0], routing)
    after = _run_capacity(
        prep,
        query,
        (plan,),
        ng.Outputs(edge_flows=True),
        1,
        deliveries=(ng.Case(capacities={2: 0}),),
    )
    assert after.requested.tolist() == [[8]]
    assert after.delivered.tolist() == [[2]]
    assert after.edge_drops.tolist() == [[6]]
    assert after.outputs.edge_flows.links[0, 0, :, 0].tolist() == [8, 2, 0]


def _assert_tail_costs(costs, routing):
    if isinstance(routing, ng.Mesh):
        assert [(item.cost, item.delivered_units) for item in costs.bins] == [
            (2, 2),
            (3, 6),
        ]
    else:
        assert [(item.marginal_cost, item.units) for item in costs.bins] == [
            (3, 6),
            (2, 2),
        ]


def test_lossy_te_replays_both_tails_without_duplicate_injections():
    result = _placement(
        ("A", "B", "C"),
        ((0, 1, 4, 1), (0, 2, 6, 2)),
        (("pool", 0, (1, 2), 10),),
        (ng.Case(last_resort=ng.Elements(nodes=(1,))),),
        ng.Mesh("m", 1, ng.DistributedTE(), admission="none"),
        costs=True,
    )
    assert (
        result.requested.tolist()
        == result.admitted.tolist()
        == result.delivered.tolist()
        == [[10]]
    )
    assert result.outputs.loads.tolist() == [[[4, 0], [6, 0]]]
    rerun = result.outputs.forwarding[0]._run(outputs=ng.Outputs(loads=True), workers=1)
    assert rerun.requested.tolist() == rerun.delivered.tolist() == [[10]]
    assert rerun.outputs.loads.tolist() == [[[4, 0], [6, 0]]]


def test_counted_te_source_pool_keeps_distinct_ingress_for_each_tail():
    net = Network(
        ("A0", "A1", "B", "C", "X"),
        (0, 1, 4, 4),
        (4, 4, 2, 3),
        (10, 10, 10, 6),
        (1, 1, 1, 2),
    )
    demand = Demand(
        "d", 10, ng.Flow((0, 1), (2, 3)), ng.Mesh("m", 1, ng.CentralizedTE("optimized"))
    )
    prepared = ng_prepare(net, demands={"d": (demand,)}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(
        prepared,
        cases=(ng.Case(last_resort=ng.Elements(nodes=(2,))),),
        outputs=ng.Outputs(loads=True, edge_flows=True, forwarding=True),
        workers=1,
    )
    assert result.ingress == (
        ng.SyntheticIngress(0, 0, 2),
        ng.SyntheticIngress(0, 0, 3),
        ng.SyntheticIngress(0, 1, 2),
        ng.SyntheticIngress(0, 1, 3),
    )
    assert result.outputs.edge_flows.ingress.tolist() == [[[4, 6, 0, 0]]]
    replay = result.outputs.forwarding[0]._run(
        outputs=ng.Outputs(loads=True), workers=1
    )
    assert result.delivered.tolist() == replay.delivered.tolist() == [[10]]
    assert (
        result.outputs.loads.tolist()
        == replay.outputs.loads.tolist()
        == [[[10, 0], [0, 0], [4, 0], [6, 0]]]
    )
    query = CapacityQuery((demand.flows,), demand.forwarding, offer=10)
    plan = ng.Case(last_resort=ng.Elements(nodes=(2,)))
    independent = query.run(
        prepared,
        cases=(plan,),
        outputs=ng.Outputs(edge_flows=True, forwarding=True),
        workers=1,
    )
    assert independent.ingress == result.ingress
    assert independent.outputs.edge_flows.ingress.tolist() == [[[4, 6, 0, 0]]]
    after = _run_capacity(
        prepared,
        query,
        (plan,),
        ng.Outputs(edge_flows=True),
        1,
        deliveries=(ng.Case(capacities={3: 0}),),
    )
    assert after.requested.tolist() == [[10]]
    assert after.delivered.tolist() == [[4]]
    assert after.edge_drops.tolist() == [[6]]


@pytest.mark.parametrize(
    "routing",
    [
        ng.ForwardingModel(ng.ShortestPaths()),
        ng.ForwardingModel(ng.CentralizedTE("optimized")),
        ng.Mesh("m", 1, ng.DistributedTE()),
    ],
)
def test_drain_cannot_reopen_a_nontransit_router(routing):
    net = Network(
        ("A", "B", "C", "D", "X"),
        (0, 0, 4, 0, 3),
        (1, 4, 2, 3, 2),
        (10,) * 5,
        (1, 1, 1, 3, 3),
        routing_domains=(RoutingDomain((4,), transit=False),),
    )
    pair = ng.Flow((0,), (1, 2))
    demand = Demand("d", 8, pair, routing)
    prep = ng_prepare(net, demands={"d": (demand,)}, units=UnitsSettings(1))
    case = ng.Case(last_resort=ng.Elements(nodes=(1,)))
    result = PlacementQuery("d").run(
        prep,
        cases=(case,),
        outputs=ng.Outputs(loads=True, forwarding=True),
        workers=1,
    )
    expected = [[[0, 0], [0, 0], [0, 0], [8, 0], [8, 0]]]
    assert result.delivered.tolist() == [[8]]
    assert result.outputs.loads.tolist() == expected
    replay = result.outputs.forwarding[0]._run(
        outputs=ng.Outputs(loads=True), workers=1
    )
    assert replay.outputs.loads.tolist() == expected
    query = CapacityQuery(
        (pair,),
        routing,
        offer=8,
        design_demand=8 if isinstance(routing, ng.Mesh) else None,
    )
    measured = query.run(
        prep,
        workers=1,
        cases=(case,),
        outputs=ng.Outputs(edge_flows=True),
    )
    assert measured.delivered.tolist() == [[8]]
    assert measured.outputs.edge_flows.links[0].tolist() == expected


def test_mixed_and_marked_only_claims_share_one_fallback_lsp():
    net = Network(
        ("A", "B", "C", "X"),
        (0, 3, 3, 3),
        (3, 2, 1, 1),
        (20, 6, 5, 5),
        (1, 1, 1, 2),
    )
    mesh = ng.Mesh("m", 1, ng.CentralizedTE("optimized"))
    demands = (
        Demand("mixed", 8, ng.Flow((0,), (1, 2)), mesh),
        Demand("only-marked", 8, ng.Flow((0,), (1,)), mesh),
    )
    prep = ng_prepare(net, demands={"d": demands}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(
        prep,
        cases=(ng.Case(last_resort=ng.Elements(nodes=(1,))),),
        outputs=ng.Outputs(loads=True, forwarding=True),
        workers=1,
    )
    # One shared LSP to B carries 5 and C carries 6. Fair sharing of the
    # total 11 gives the B-only row all 5 from B and the mixed row 6 from C.
    assert result.delivered.tolist() == [[6, 5]]
    expected = [[[11, 0], [6, 0], [5, 0], [0, 0]]]
    assert result.outputs.loads.tolist() == expected
    replay = result.outputs.forwarding[0]._run(
        outputs=ng.Outputs(loads=True), workers=1
    )
    assert replay.outputs.loads.tolist() == expected


def test_fitting_clear_mesh_tails_does_not_readmit_an_unrelated_lossy_row():
    net = Network(
        ("A", "B", "C", "S", "T"), (0, 0, 3), (1, 2, 4), (10, 6, 6), (1, 2, 1)
    )
    demands = (
        Demand(
            "a",
            8,
            ng.Flow((0,), (1, 2)),
            ng.Mesh("m", 1, ng.CentralizedTE("optimized"), admission="none"),
        ),
        Demand(
            "z",
            10,
            ng.Flow((3,), (4,)),
            ng.ForwardingModel(ng.ShortestPaths(), admission="none"),
        ),
    )
    prep = ng_prepare(net, demands={"d": demands}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(
        prep,
        cases=(ng.Case(last_resort=ng.Elements(nodes=(1,))),),
        outputs=ng.Outputs(loads=True, forwarding=True, drops_by_edge=True),
        workers=1,
    )
    assert result.delivered.tolist() == [[8, 6]]
    assert result.outputs.loads.tolist() == [[[2, 0], [6, 0], [6, 0]]]
    assert result.source_drops.tolist() == [[0, 0]]
    assert result.edge_drops.tolist() == [[0, 4]]
    assert result.outputs.drops_by_edge[0, 1] == (
        ng.EdgeAmount(ng.DirectedLink(2, 3), 4),
    )


def test_marked_mesh_replay_retains_crossing_claim_refusal():
    net = Network(
        ("s", "m", "a", "b"),
        (0, 1, 1, 2),
        (1, 2, 2, 3),
        (30, 8, 9, 8),
        (1, 1, 2, 1),
    )
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("equal"))
    demands = (
        Demand("combine", 17, ng.Flow((0,), (2, 3)), mesh),
        Demand("other", 10, ng.Flow((0,), (1,)), mesh),
    )
    prep = ng_prepare(net, demands={"d": demands}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(
        prep,
        cases=(ng.Case(last_resort=ng.Elements(nodes=(2,))),),
        outputs=ng.Outputs(forwarding=True),
        workers=1,
    )
    assert result.delivered.tolist() == [[17, 10]]
    with pytest.raises(
        ng.InputError, match="passes tail a of the same combined destination"
    ) as error:
        result.outputs.forwarding[0]._run(
            cases=(ng.Case(capacities={0: 4}),), workers=1
        )
    assert error.value.path == ("demands", "combine", "destinations")


def test_pinned_routes_ignore_both_address_operands():
    net = Network(("A", "B", "C"), (0, 0), (1, 2), (10, 10), (1, 2))
    forwarding = ng.ForwardingModel(
        ng.PinnedRoutes(("b", "c")),
        routes={
            "b": ng.RouteSpec(links=(0,), head=0),
            "c": ng.RouteSpec(links=(1,), head=0),
        },
    )
    demand = Demand("d", 8, ng.Flow((0,), (1, 2)), forwarding)
    prepared = ng_prepare(net, demands={"d": (demand,)}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(
        prepared,
        cases=(
            ng.Case(),
            ng.Case(last_resort=ng.Elements(nodes=(1,)), prefix_metrics={1: 10}),
        ),
        workers=1,
        outputs=ng.Outputs(loads=True),
    )
    assert result.delivered.tolist() == [[8], [8]]
    assert result.outputs.loads.tolist() == [[[4, 0], [4, 0]]] * 2


def test_pinned_node_walk_does_not_change_physical_links_on_a_soft_metric_change():
    net = Network(("A", "B"), (0, 0), (1, 1), (10, 10), (1, 2))
    forwarding = ng.ForwardingModel(
        ng.PinnedRoutes(("p",)), routes={"p": ng.RouteSpec(nodes=(0, 1))}
    )
    demand = Demand("d", 8, ng.Flow((0,), (1,)), forwarding)
    prepared = ng_prepare(net, demands={"d": (demand,)}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(
        prepared,
        cases=(ng.Case(), ng.Case(metrics={0: 11}), ng.Case(links=(0,))),
        workers=1,
        outputs=ng.Outputs(loads=True),
    )
    assert result.delivered.tolist() == [[8], [8], [0]]
    assert result.outputs.loads.tolist() == [
        [[8, 0], [0, 0]],
        [[8, 0], [0, 0]],
        [[0, 0], [0, 0]],
    ]


@pytest.mark.parametrize("offer", [8, None])
def test_tied_ordinary_next_hops_stay_installed_when_continuations_differ(offer):
    net = Network(
        ("S", "X", "Y", "T"),
        (0, 1, 1, 0, 2),
        (1, 3, 3, 2, 3),
        (10, 10, 10, 10, 10),
        (1, 1, 20, 1, 1),
    )
    prepared = ng_prepare(net, units=UnitsSettings(1))
    query = CapacityQuery(
        (ng.Flow((0,), (3,)),),
        ng.ForwardingModel(ng.ShortestPaths(), admission="none"),
        offer=offer,
    )
    plan = ng.Case(last_resort=ng.Elements(links=(0, 1, 3)))
    result = query.run(
        prepared,
        workers=1,
        cases=(plan,),
        outputs=ng.Outputs(edge_flows=True, cost_distribution=True, forwarding=True),
    )
    units = 4 if offer is not None else 10
    assert result.delivered.tolist() == [[2 * units]]
    assert result.outputs.edge_flows.links[0, 0, :, 0].tolist() == [
        units,
        0,
        units,
        units,
        units,
    ]
    assert result.outputs.edge_flows.links[0, 0, :, 1].tolist() == [0] * 5
    assert result.outputs.cost_distribution[0, 0] == ng.Unavailable("mixed_cost_dag")
    after = _run_capacity(
        prepared,
        query,
        (plan,),
        ng.Outputs(edge_flows=True),
        1,
        deliveries=(ng.Case(capacities={2: 0}),),
    )
    assert after.requested.tolist() == [[2 * units]]
    assert after.delivered.tolist() == [[units]]
    assert after.outputs.edge_flows.links[0, 0, :, 0].tolist() == [
        units,
        0,
        0,
        units,
        units,
    ]


@pytest.mark.parametrize(
    "routing",
    [
        ng.Mesh("m", 1, ng.DistributedTE()),
        ng.Mesh("m", 1, ng.CentralizedTE("optimized")),
    ],
)
def test_counted_te_sends_a_tunnel_over_the_clean_link(routing):
    result = _placement(
        ("S", "T"),
        ((0, 1, 10, 1), (0, 1, 10, 5)),
        (("d", 0, 1, 8),),
        (ng.Case(), ng.Case(last_resort=ng.Elements(edges=(ng.DirectedLink(0, 0),)))),
        routing,
    )
    assert result.delivered.tolist() == [[8], [8]]
    assert result.outputs.loads.tolist() == [[[8, 0], [0, 0]], [[0, 0], [8, 0]]]
    assert [f.programs[0].tunnels[0].hops for f in result.outputs.forwarding] == [
        (ng.DirectedLink(0, 0),),
        (ng.DirectedLink(1, 0),),
    ]


def test_marks_keep_their_physical_direction_when_metrics_reorder_edges():
    result = _placement(
        ("S", "T"),
        ((0, 1, 10, 1), (0, 1, 10, 3)),
        (("d", 0, 1, 8),),
        (
            ng.Case(metrics={0: 5}),
            ng.Case(metrics={0: 5}, last_resort=ng.Elements(links=(1, 1))),
            ng.Case(nodes=(0,), last_resort=ng.Elements(links=(0, 1))),
        ),
    )
    assert result.delivered.tolist() == [[8], [8], [0]]
    assert result.outputs.loads.tolist() == [
        [[0, 0], [8, 0]],
        [[8, 0], [0, 0]],
        [[0, 0], [0, 0]],
    ]


@pytest.mark.parametrize(
    ("elements", "path", "reason"),
    [
        (ng.Elements(nodes=(2,)), ("nodes", 0), "unknown node"),
        (ng.Elements(links=(1,)), ("links", 0), "unknown link"),
        (
            ng.Elements(edges=(ng.SyntheticIngress(0, 0),)),
            ("edges", 0),
            "a case names physical elements",
        ),
    ],
)
def test_last_resort_refuses_nonphysical_marks_at_their_paths(elements, path, reason):
    with pytest.raises(ng.InputError, match=reason) as error:
        _placement(
            ("S", "T"),
            ((0, 1, 10, 1),),
            (("d", 0, 1, 8),),
            (ng.Case(last_resort=elements),),
        )
    assert error.value.path == ("cases", 0, "last_resort", *path)
