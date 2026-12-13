"""Which final placement records distinguish delivered traffic by path."""

from collections import Counter

import pytest
from netlab_model import PathCostBin

import ngraph as ng
from ngraph._errors import _PlacementCostRefusal
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.controller.helpers import demand as controller_demand
from tests.controller.helpers import prepared as prepare_controller
from tests.prepared import prepare as ng_prepare

D = ng.DirectedLink
LOSSY = ng.ForwardingModel(ng.ShortestPaths(allocation="equal"), admission="none")
FINAL = ng.Outputs(
    edge_flows=True, by_source=True, by_tunnel=True, drops_by_edge=True, forwarding=True
)
COST = ng.Outputs(cost_distribution=True)
BASE = (ng.Case(),)


def _prepare(network, sources, targets, rate, policy=LOSSY):
    demand = Demand("d", rate, ng.Flow(sources, targets), forwarding=policy)
    return ng_prepare(network, demands={"d": (demand,)}, units=UnitsSettings(1))


def _place(prepared, cases=BASE):
    return PlacementQuery("d").run(prepared, cases=cases, outputs=FINAL, workers=1)


def _cost(prepared, cases=BASE):
    result = PlacementQuery("d").run(prepared, cases=cases, outputs=COST, workers=1)
    return result.outputs.cost_distribution[0, 0].bins


def _check_cost_refusal(error, cls, reason):
    assert type(error) is cls
    assert error.path == ("outputs", "cost_distribution")
    assert error.value is True
    assert str(error) == f"outputs.cost_distribution: {reason}, got True"


def _entries(program, flows):
    """Join the published hops and delivered amounts by entry, not by position."""
    hops = {entry.entry_id: entry.hops for entry in program.tunnels}
    return tuple((hops[flow.entry_id], flow.delivered) for flow in flows)


def _entry_bins(entries, delays):
    bins = Counter()
    for hops, delivered in entries:
        if delivered:
            assert hops is not None
            # A synthetic hop is not a physical transmission.
            delay = sum(delays[hop] for hop in hops if isinstance(hop, D))
            bins[delay] += delivered
    return dict(bins)


def _diamond(branch_capacity=10):
    return Network(
        ("S", "A", "B", "T"),
        (0, 1, 0, 2),
        (1, 3, 2, 3),
        (10, 10, 10, branch_capacity),
        (1,) * 4,
        node_local_repair=(False,) * 4,
        node_switchover=(False,) * 4,
    )


def test_branch_loss_counts_only_the_final_hop_to_delivery():
    prepared = _prepare(_diamond(1), (0,), (3,), 4)
    result = _place(prepared)
    assert result.delivered.tolist() == [[3]]
    assert result.outputs.by_source[0, 0] == (ng.SourceFlow(0, 4, 4, 3, 0, 1),)
    assert result.outputs.by_tunnel[0, 0] == ()
    assert result.outputs.drops_by_edge[0, 0] == (ng.EdgeAmount(D(3, 2), 1),)
    links = result.outputs.edge_flows.links[0, 0]
    assert links.tolist() == [[2, 0], [2, 0], [2, 0], [1, 0]]
    # Each exit has one history. The upstream S-B load includes a lost unit.
    assert {1 + 2: links[1, 0], 3 + 5: links[3, 0]} == {3: 2, 8: 1}
    assert _cost(prepared) == (PathCostBin(2, 2, 3),)


def test_shared_last_link_keeps_which_source_delivered():
    network = Network(
        ("A", "B", "M", "T"), (0, 1, 2), (2, 2, 3), (10, 10, 1), (1, 3, 1)
    )
    prepared = _prepare(network, (0, 1), (3,), 2)
    result = _place(prepared)
    assert result.delivered.tolist() == [[1]]
    assert result.outputs.edge_flows.links[0, 0].tolist() == [[1, 0], [1, 0], [1, 0]]
    rows = result.outputs.by_source[0, 0]
    assert rows == (ng.SourceFlow(0, 1, 1, 1, 0, 0), ng.SourceFlow(1, 1, 1, 0, 0, 1))
    delay_by_source = {0: 1 + 1, 1: 3 + 1}
    assert {
        delay_by_source[row.source]: row.delivered for row in rows if row.delivered
    } == {2: 1}
    assert _cost(prepared) == (PathCostBin(2, 2, 1),)


@pytest.mark.parametrize(
    ("slow_exit", "expected", "within_four"),
    [
        pytest.param(
            5, {((3, 2), (8, 1)), ((3, 1), (5, 1), (6, 1))}, {1, 2}, id="ambiguous"
        ),
        pytest.param(2, {((3, 2), (5, 1))}, {2}, id="same-exit-delay"),
    ],
)
def test_merge_split_keeps_margins_but_not_the_pairing(
    slow_exit, expected, within_four
):
    network = Network(
        ("S", "A", "B", "M", "C", "D", "T"),
        (0, 0, 1, 2, 3, 3, 4, 5),
        (1, 2, 3, 3, 4, 5, 6, 6),
        (2, 1, 2, 1, 2, 1, 2, 1),
        (1,) * 8,
    )
    prepared = _prepare(network, (0,), (6,), 3)
    result = _place(prepared)
    assert result.delivered.tolist() == [[3]]
    assert result.outputs.by_source[0, 0] == (ng.SourceFlow(0, 3, 3, 3, 0, 0),)
    assert result.outputs.by_tunnel[0, 0] == ()
    assert result.outputs.forwarding[0].programs[0].tunnels == ()
    links = result.outputs.edge_flows.links[0, 0]
    assert links.tolist() == [[2, 0], [1, 0]] * 4
    assert _cost(prepared) == (PathCostBin(4, 4, 3),)

    # The single unit from B can take either exit. Fill C's two slots and D's
    # one slot with A's units in each case. The engine publishes no pairing.
    suffixes = [2] * links[4, 0] + [slow_exit] * links[5, 0]
    histograms = set()
    for b_exit in (0, len(suffixes) - 1):
        bins = Counter(s + (3 if i == b_exit else 1) for i, s in enumerate(suffixes))
        histograms.add(tuple(sorted(bins.items())))
    assert histograms == expected
    bounds = {4: within_four}
    if slow_exit == 5:
        # All paths lie on one side at 2 or 8 ms. At 5 ms the count happens
        # to agree across the pairings, but the paths straddle the bound.
        bounds.update({2: {0}, 5: {2}, 8: {3}})
    assert {
        limit: {sum(n for delay, n in bins if delay <= limit) for bins in histograms}
        for limit in bounds
    } == bounds


def test_pinned_paths_keep_the_direction_of_the_shared_link():
    network = Network(
        ("S", "A", "B", "T"), (0, 0, 1, 1, 2), (1, 2, 2, 3, 3), (10,) * 5, (1,) * 5
    )
    policy = ng.ForwardingModel(
        ng.PinnedRoutes(("ab", "ba")),
        routes={
            "ab": ng.RouteSpec(nodes=(0, 1, 2, 3)),
            "ba": ng.RouteSpec(nodes=(0, 2, 1, 3)),
        },
    )
    prepared = _prepare(network, (0,), (3,), 2, policy)
    result = _place(prepared)
    assert result.delivered.tolist() == [[2]]
    assert result.outputs.edge_flows.links[0, 0].tolist() == [
        [1, 0],
        [1, 0],
        [1, 1],
        [1, 0],
        [1, 0],
    ]
    entries = _entries(
        result.outputs.forwarding[0].programs[0], result.outputs.by_tunnel[0, 0]
    )
    assert entries == (
        ((D(0, 0), D(2, 1), D(4, 2)), 1),
        ((D(1, 0), D(2, 2), D(3, 1)), 1),
    )
    assert _entry_bins(
        entries,
        {D(0, 0): 1, D(1, 0): 1, D(2, 1): 2, D(2, 2): 7, D(3, 1): 1, D(4, 2): 1},
    ) == {4: 1, 9: 1}
    assert _cost(prepared) == (PathCostBin(3, 3, 2),)


def test_mesh_entries_keep_virtual_ingress_separate_from_physical_cost():
    network = Network(("S0", "S1", "T"), (0, 1), (2, 2), (5, 5), (1, 1))
    policy = ng.Mesh("gold", 2, ng.CentralizedTE("optimized"))
    prepared = _prepare(network, (0, 1), (2,), 10, policy)
    result = _place(prepared)
    assert result.delivered.tolist() == [[10]]
    entries = _entries(
        result.outputs.forwarding[0].programs[0], result.outputs.by_tunnel[0, 0]
    )
    assert entries == (
        ((ng.SyntheticIngress(0, 0), D(0, 0)), 5),
        ((ng.SyntheticIngress(0, 1), D(1, 1)), 5),
    )
    assert _entry_bins(entries, {D(0, 0): 1, D(1, 1): 1}) == {1: 10}
    assert _cost(prepared) == (PathCostBin(2, 1, 10),)


@pytest.mark.parametrize("allocation", ["equal", "weighted"])
def test_prefix_tie_keeps_both_exit_loads_despite_cost_refusal(allocation):
    network = Network(("A", "B", "C"), (0, 0), (1, 2), (10, 10), (1, 11))
    prepared = _prepare(
        network, (0,), (1, 2), 10, ng.ForwardingModel(ng.ShortestPaths(allocation))
    )
    # Without the tie, the same cost reading succeeds on the shorter path.
    assert _cost(prepared) == (PathCostBin(1, 1, 10),)
    cases = (ng.Case(), ng.Case(prefix_metrics={1: 10}))
    result = _place(prepared, cases)
    assert result.delivered.tolist() == [[10], [10]]
    assert result.outputs.by_tunnel[1, 0] == ()
    assert result.outputs.by_source[1, 0] == (ng.SourceFlow(0, None, 10, 10, 0, 0),)
    links = result.outputs.edge_flows.links[1, 0]
    assert links.tolist() == [[5, 0], [5, 0]]
    assert {1: links[0, 0], 11: links[1, 0]} == {1: 5, 11: 5}
    with pytest.raises(_PlacementCostRefusal) as found:
        _cost(prepared, cases)
    _check_cost_refusal(
        found.value,
        _PlacementCostRefusal,
        "case 1: demand 'd': shortest-path DAG does not give one actual cost per delivering source",
    )
    assert found.value.case == 1


def test_optimized_shortest_paths_keep_the_pairing_at_a_merge():
    network = Network(
        ("S", "M", "T"), (0, 0, 1, 1), (1, 1, 2, 2), (2, 1, 2, 1), (1,) * 4
    )
    policy = ng.ForwardingModel(ng.ShortestPaths(allocation="optimized"))
    prepared = _prepare(network, (0,), (2,), 3, policy)
    result = _place(prepared)
    assert result.delivered.tolist() == [[3]]
    assert result.outputs.edge_flows.links[0, 0].tolist() == [
        [2, 0],
        [1, 0],
        [2, 0],
        [1, 0],
    ]
    entries = _entries(
        result.outputs.forwarding[0].programs[0], result.outputs.by_tunnel[0, 0]
    )
    assert entries == (((D(0, 0), D(2, 1)), 2), ((D(1, 0), D(3, 1)), 1))
    assert _entry_bins(entries, {D(0, 0): 1, D(1, 0): 3, D(2, 1): 2, D(3, 1): 5}) == {
        3: 2,
        8: 1,
    }
    assert _cost(prepared) == (PathCostBin(2, 2, 3),)

    # Equal-split forwarding on the same links has the same margins but no entries.
    equal = _place(_prepare(network, (0,), (2,), 3))
    assert equal.delivered.tolist() == [[3]]
    assert equal.outputs.edge_flows.links[0, 0].tolist() == [
        [2, 0],
        [1, 0],
        [2, 0],
        [1, 0],
    ]
    assert equal.outputs.by_tunnel[0, 0] == ()
    assert equal.outputs.forwarding[0].programs[0].tunnels == ()


def _check_pinned_cost_refusal(prepared, cases=BASE, *, case=0):
    with pytest.raises(_PlacementCostRefusal) as found:
        _cost(prepared, cases)
    _check_cost_refusal(
        found.value,
        _PlacementCostRefusal,
        f"case {case}: demand 'd': pinned DAG forwarding does not expose final path attribution for all delivered traffic",
    )
    assert found.value.case == case


@pytest.mark.parametrize(
    ("exits", "bins"),
    [((D(2, 1), D(3, 1)), {3: 1, 8: 1}), ((D(3, 1), D(2, 1)), {5: 1, 6: 1})],
    ids=("aligned", "crossed"),
)
def test_pinned_support_pair_different_paths_same_final_records(exits, bins):
    network = Network(("S", "M", "T"), (0, 0, 1, 1), (1, 1, 2, 2), (10,) * 4, (1,) * 4)
    supports = {"a": (D(0, 0), exits[0]), "b": (D(1, 0), exits[1])}
    policy = ng.ForwardingModel(
        ng.PinnedRoutes(tuple(supports)),
        supports=supports,
        routes={name: ng.RouteSpec(head=0, support=name) for name in supports},
    )
    prepared = _prepare(network, (0,), (2,), 2, policy)
    result = _place(prepared)
    assert result.delivered.tolist() == [[2]]
    assert result.outputs.edge_flows.links[0, 0].tolist() == [[1, 0]] * 4
    assert result.outputs.by_source[0, 0] == (ng.SourceFlow(0, None, 2, 2, 0, 0),)
    assert result.outputs.by_tunnel[0, 0] == ()
    assert result.outputs.forwarding[0].programs[0].tunnels == ()
    # Each support specifies one route. Their distinct entry/exit pairings
    # give different bins although the placement reports the same margins.
    assert {
        delay + {D(2, 1): 2, D(3, 1): 5}[exit_]: 1
        for delay, exit_ in zip((1, 3), exits, strict=True)
    } == bins
    _check_pinned_cost_refusal(prepared)
    cut = ng.Case(links=(0, 1))
    assert _cost(prepared, (cut,)) == ()
    _check_pinned_cost_refusal(prepared, (cut, ng.Case()), case=1)


def test_pinned_support_beside_explicit_path_only_reports_the_explicit_entry():
    network = Network(("S", "M", "T"), (0, 1, 1), (1, 2, 2), (10, 10, 10), (1, 1, 2))
    policy = ng.ForwardingModel(
        ng.PinnedRoutes(("fixed", "split")),
        supports={"both": (D(0, 0), D(1, 1), D(2, 1))},
        routes={
            "fixed": ng.RouteSpec(nodes=(0, 1, 2)),
            "split": ng.RouteSpec(head=0, support="both"),
        },
    )
    prepared = _prepare(network, (0,), (2,), 4, policy)
    result = _place(prepared)
    assert result.delivered.tolist() == [[4]]
    assert result.outputs.edge_flows.links[0, 0].tolist() == [[4, 0], [3, 0], [1, 0]]
    assert _entries(
        result.outputs.forwarding[0].programs[0], result.outputs.by_tunnel[0, 0]
    ) == (((D(0, 0), D(1, 1)), 2),)
    _check_pinned_cost_refusal(prepared)


def test_wcmp_tree_keeps_branch_delivery_despite_cost_refusal():
    prepared = prepare_controller(
        [
            ("S", "U", 30),
            ("S", "C", 10),
            ("U", "A", 10),
            ("U", "B", 20),
            ("A", "T", 10),
            ("B", "T", 20),
            ("C", "T", 10),
        ],
        "^(U|A|B|C)$",
        "^(S|T)$",
        [controller_demand("^S$", "^T$", 40, id="s")],
    )
    result = _place(prepared)
    assert result.requested.tolist() == [[40]]
    assert result.delivered.tolist() == [[30]]
    assert result.outputs.by_source[0, 0] == (ng.SourceFlow(3, None, 30, 30, 0, 0),)
    assert result.outputs.by_tunnel[0, 0] == ()
    # Sorted links are A-T, B-T, C-T, S-C, S-U, U-A and U-B.
    links = result.outputs.edge_flows.links[0, 0]
    assert links.tolist() == [[10, 0]] * 4 + [[20, 0], [10, 0], [10, 0]]
    assert {1 + 1 + 1: links[0, 0], 1 + 2 + 2: links[1, 0], 9 + 1: links[2, 0]} == {
        3: 10,
        5: 10,
        10: 10,
    }
    with pytest.raises(ng.InputError) as found:
        _cost(prepared)
    _check_cost_refusal(
        found.value,
        ng.InputError,
        "demand 's': WCMP controller tables do not expose final path attribution",
    )


@pytest.mark.parametrize(
    "explicit", [False, True], ids=("shortest-paths", "explicit-routes")
)
def test_installed_capture_keeps_target_delivery_without_recomputing(explicit):
    policy = (
        ng.ForwardingModel(
            ng.PinnedRoutes(("fast", "slow")),
            routes={
                "fast": ng.RouteSpec(nodes=(0, 1, 3)),
                "slow": ng.RouteSpec(nodes=(0, 2, 3)),
            },
            admission="none",
        )
        if explicit
        else LOSSY
    )
    prepared = _prepare(_diamond(), (0,), (3,), 4, policy)
    (installed,) = _place(prepared).outputs.forwarding
    cases = (ng.Case(), ng.Case(links=(1,)))
    replay = installed._run(
        cases=cases,
        outputs=ng.Outputs(
            edge_flows=True, by_source=True, by_tunnel=True, drops_by_edge=True
        ),
        workers=1,
    )
    assert replay.delivered.tolist() == [[4], [2]]
    assert replay.outputs.by_source[:, 0].tolist() == [
        (ng.SourceFlow(0, 4, 4, 4, 0, 0),),
        (ng.SourceFlow(0, 4, 4, 2, 0, 2),),
    ]
    assert replay.outputs.edge_flows.links[:, 0].tolist() == [
        [[2, 0], [2, 0], [2, 0], [2, 0]],
        [[2, 0], [0, 0], [2, 0], [2, 0]],
    ]
    assert replay.outputs.drops_by_edge[:, 0].tolist() == [
        (),
        (ng.EdgeAmount(D(1, 1), 2),),
    ]
    program = installed.programs[0]
    fast, slow = (D(0, 0), D(1, 1)), (D(2, 0), D(3, 2))
    if explicit:
        assert replay.outputs.by_tunnel[1, 0] == (
            ng.TunnelFlow(0, 0, "blackholed", 2, 0, 2),
            ng.TunnelFlow(1, 0, "up", 2, 2, 0),
        )
        entries = [_entries(program, flows) for flows in replay.outputs.by_tunnel[:, 0]]
        assert entries == [((fast, 2), (slow, 2)), ((fast, 0), (slow, 2))]
        delays = {D(0, 0): 1, D(1, 1): 2, D(2, 0): 3, D(3, 2): 5}
        assert [_entry_bins(row, delays) for row in entries] == [{3: 2, 8: 2}, {8: 2}]
    else:
        assert program.tunnels == ()
        assert replay.outputs.by_tunnel[:, 0].tolist() == [(), ()]
        exit_links = replay.outputs.edge_flows.links[:, 0, (1, 3), 0]
        assert [
            {d: n for d, n in zip((3, 8), row, strict=True) if n} for row in exit_links
        ] == [{3: 2, 8: 2}, {8: 2}]
    with pytest.raises(ng.InputError) as found:
        installed._run(cases=cases, outputs=COST, workers=1)
    _check_cost_refusal(
        found.value,
        ng.InputError,
        "installed forwarding replay does not expose final path attribution",
    )
