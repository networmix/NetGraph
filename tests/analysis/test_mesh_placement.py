"""A mesh installs one set per pair, not one per fair claimant."""

from collections import Counter

import pytest

import ngraph as ng
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.prepared import prepare as ng_prepare
from tests.prepared import run_scale


def _place(net, demands):
    prepared = ng_prepare(net, demands={"d": demands}, units=UnitsSettings(1))
    return PlacementQuery("d").run(
        prepared,
        workers=1,
        outputs=ng.Outputs(
            forwarding=True,
            loads=True,
            plan=True,
            by_tunnel=True,
            edge_reservations=True,
            edge_flows=True,
            drops_by_edge=True,
        ),
    )


def _set(programs):
    return {
        (t.head, t.destination, t.local_index, t.hops)
        for program in programs
        for t in program.tunnels
    }


def _rows(mesh, flow, rates):
    return tuple(
        Demand(name, rate, flow, mesh)
        for name, rate in zip(("web", "web2"), rates, strict=False)
    )


def test_same_pair_uses_one_declared_count():
    net = Network(("s", "t"), (0, 0), (1, 1), (32, 32), (1, 1))
    mesh = ng.Mesh("gold", 16, ng.CentralizedTE("equal"))
    result = _place(net, _rows(mesh, ng.Flow((0,), (1,)), (32, 32)))
    forward = result.outputs.forwarding[0]
    assert len(_set(forward.programs)) == 16
    assert [len(row.tunnels) for row in forward.programs] == [16, 16]
    assert result.delivered.tolist() == [[32, 32]]
    assert result.outputs.loads.tolist() == [[[32, 0], [32, 0]]]
    assert forward._run().delivered.tolist() == [[32, 32]]


@pytest.mark.parametrize("routing", [ng.CentralizedTE("equal"), ng.DistributedTE()])
def test_shared_set_keeps_two_labelled_claims(routing):
    net = Network(("s", "t"), (0, 0), (1, 1), (200, 200), (1, 1))
    mesh = ng.Mesh("gold", 2, routing)
    result = _place(net, _rows(mesh, ng.Flow((0,), (1,)), (300, 200)))
    assert result.delivered.tolist() == [[240, 160]]
    left, right = result.outputs.by_tunnel[0]
    assert [t.assigned for t in left] == [120, 120]
    assert [t.assigned for t in right] == [80, 80]
    assert result.outputs.loads.tolist() == [[[200, 0], [200, 0]]]
    assert len(_set(result.outputs.forwarding[0].programs)) == 2


def test_indivisible_rows_use_the_shared_set_split_once():
    net = Network(("s", "t"), (0, 0), (1, 1), (1, 1), (1, 1))
    mesh = ng.Mesh("gold", 2, ng.CentralizedTE("equal"))
    result = _place(net, _rows(mesh, ng.Flow((0,), (1,)), (1, 1)))
    assert result.delivered.tolist() == [[1, 1]]
    assert result.outputs.loads.tolist() == [[[1, 0], [1, 0]]]
    assert [tuple(t.assigned for t in row) for row in result.outputs.by_tunnel[0]] == [
        (1, 0),
        (0, 1),
    ]


def test_rows_take_the_lsps_in_one_sequence():
    # Unit 0 of the four is web's. Units 1, 2 and 3 are web2's, on LSPs 1, 0 and 1.
    net = Network(("s", "t"), (0, 0), (1, 1), (4, 4), (1, 1))
    mesh = ng.Mesh("gold", 2, ng.CentralizedTE("equal"), admission="none")
    result = _place(net, _rows(mesh, ng.Flow((0,), (1,)), (1, 3)))
    assert [tuple(t.assigned for t in row) for row in result.outputs.by_tunnel[0]] == [
        (1, 0),
        (1, 2),
    ]


def test_equal_source_overlap_uses_one_set_at_common_head():
    net = Network(
        ("S0", "S1", "S2", "T"), (0, 1, 2), (3, 3, 3), (10, 10, 10), (1, 1, 1)
    )
    mesh = ng.Mesh("gold", 2, ng.CentralizedTE("equal"))
    rows = (
        Demand("a", 4, ng.Flow((0, 1), (3,)), mesh),
        Demand("b", 4, ng.Flow((1, 2), (3,)), mesh),
    )
    result = _place(net, rows)
    forward = result.outputs.forwarding[0]
    assert Counter((head, tail) for head, tail, _, _ in _set(forward.programs)) == {
        (0, 3): 2,
        (1, 3): 2,
        (2, 3): 2,
    }
    assert result.delivered.tolist() == [[4, 4]]
    assert result.outputs.loads.tolist() == [[[2, 0], [4, 0], [2, 0]]]


def test_optimized_rows_use_one_pool_and_attribute_the_same_ingress():
    net = Network(("S0", "S1", "T"), (0, 1), (2, 2), (4, 4), (1, 1))
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("optimized"))
    result = _place(net, _rows(mesh, ng.Flow((0, 1), (2,)), (2, 2)))
    forward = result.outputs.forwarding[0]
    ((head, tail, entry, hops),) = _set(forward.programs)
    assert (head, tail, hops) == (
        ng.PoolHead(0),
        2,
        (ng.SyntheticIngress(0, 0), ng.DirectedLink(0, 0)),
    )
    assert result.ingress == (ng.SyntheticIngress(0, 0), ng.SyntheticIngress(0, 1))
    assert result.outputs.edge_flows.ingress.tolist() == [[[2, 0], [2, 0]]]
    assert [[t.entry_id, t.assigned] for (t,) in result.outputs.by_tunnel[0]] == [
        [entry, 2],
        [entry, 2],
    ]
    assert result.outputs.loads.tolist() == [[[4, 0], [0, 0]]]
    assert forward._run().delivered.tolist() == [[2, 2]]


@pytest.mark.parametrize("admission", ["controlled", "none"])
@pytest.mark.parametrize("pooled", [False, True])
def test_combine_keeps_one_claim_and_installs_each_tail(admission, pooled):
    net = Network(("S", "T0", "T1", "S2"), (0, 0), (1, 2), (1, 10), (1, 1))
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("optimized"), admission=admission)
    row = Demand("combine", 10, ng.Flow((0, 3) if pooled else (0,), (1, 2)), mesh)
    result = _place(net, (row,))
    (program,) = result.outputs.forwarding[0].programs
    assert [t.destination for t in program.tunnels] == [1, 2]
    if pooled:
        assert [t.head for t in program.tunnels] == [ng.PoolHead(0), ng.PoolHead(0)]
        assert {(edge.owner, edge.source, edge.tail) for edge in result.ingress} == {
            (0, source, tail) for source in (0, 3) for tail in (1, 2)
        }
    # The metrics are equal. T0 can take one unit, and the other nine go to T1.
    expected = [1, 9]
    assert [t.delivered for t in result.outputs.by_tunnel[0, 0]] == expected
    assert result.delivered.tolist() == [[10]]
    assert result.outputs.loads.tolist() == [[[units, 0] for units in expected]]


def _tail_loads(names, capacities, metrics, rate, *, count=1, routing=None):
    """What a combined demand from S sends over a link to each of the named tails."""
    tails = len(names)
    net = Network(
        ("S", *names), (0,) * tails, tuple(range(1, tails + 1)), capacities, metrics
    )
    routing = routing or ng.CentralizedTE("optimized")
    mesh = ng.Mesh("gold", count, routing, admission="none")
    row = Demand("web", rate, ng.Flow((0,), tuple(range(1, tails + 1))), mesh)
    result = _place(net, (row,))
    return [out for out, _ in result.outputs.loads[0].tolist()]


@pytest.mark.parametrize("routing", [ng.CentralizedTE("optimized"), ng.DistributedTE()])
@pytest.mark.parametrize("names", [("B", "M"), ("Z", "M")])
@pytest.mark.parametrize("far", [99, 100, 101, 1000])
def test_the_cheapest_tail_comes_first(names, far, routing):
    # Neither a name nor more capacity on the far link moves the traffic there.
    assert _tail_loads(names, (far, 100), (1000, 1), 80, routing=routing) == [0, 80]
    assert _tail_loads(names, (far, 100), (1000, 1), 150, routing=routing) == [50, 100]


def test_tails_at_one_cost_share_equally_up_to_their_capacity():
    names = ("A", "B", "C")
    assert _tail_loads(names, (100, 100, 100), (1, 1, 1), 90) == [30, 30, 30]
    assert _tail_loads(names, (100, 100, 100), (1, 1, 1), 92) == [31, 31, 30]
    assert _tail_loads(names, (10, 100, 100), (1, 1, 1), 90) == [10, 40, 40]
    assert _tail_loads(names, (100, 100, 100), (1, 1, 2), 90) == [45, 45, 0]
    assert _tail_loads(names, (100, 100, 100), (1, 1, 2), 250) == [100, 100, 50]
    # Full tails leave the division first, and the last unit is given out once.
    four = ("A", "B", "C", "D")
    assert _tail_loads(four, (10, 10, 1, 10), (1,) * 4, 10) == [3, 3, 1, 3]
    assert _tail_loads(four, (1, 10, 10, 10), (1,) * 4, 10) == [1, 3, 3, 3]
    assert _tail_loads(four, (10, 1, 10, 10), (1,) * 4, 12) == [4, 1, 4, 3]
    # What fits nowhere is lost, and each tail still gets what it can take.
    assert _tail_loads(names, (100, 50, 100), (1, 1, 2), 400) == [100, 50, 100]


def test_a_detour_to_one_tail_waits_for_a_cheaper_path_to_another():
    # T0 has a link of 50 at metric 1 and one of 100 at metric 1000. T1 has metric 2.
    net = Network(("S", "T0", "T1"), (0, 0, 0), (1, 1, 2), (50, 100, 100), (1, 1000, 2))
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("optimized"), admission="none")
    result = _place(net, (Demand("web", 80, ng.Flow((0,), (1, 2)), mesh),))
    assert result.delivered.tolist() == [[80]]
    assert result.outputs.loads.tolist() == [[[50, 0], [0, 0], [30, 0]]]


def test_a_second_demand_sees_what_the_first_takes_from_a_tail():
    net = Network(("S", "T0", "T1"), (0, 0), (1, 2), (100, 100), (1, 2))
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("optimized"), admission="none")
    rows = tuple(
        Demand(name, 80, ng.Flow((0,), (1, 2)), mesh) for name in ("first", "second")
    )
    result = _place(net, rows)
    assert result.delivered.tolist() == [[80, 80]]
    assert result.outputs.loads.tolist() == [[[100, 0], [60, 0]]]


@pytest.mark.parametrize("reverse", [False, True])
def test_reservations_follow_pair_address_not_demand_order(reverse):
    names = ("s", "middle", "a" if not reverse else "z", "z" if not reverse else "a")
    net = Network(names, (0, 1, 1), (1, 2, 3), (10, 10, 10), (1, 1, 1))
    mesh = ng.Mesh("gold", 1, ng.DistributedTE(), admission="none")
    rows = (
        Demand("first", 6, ng.Flow((0,), (3,)), mesh),
        Demand("second", 6, ng.Flow((0,), (2,)), mesh),
    )
    result = _place(net, rows)
    assert result.delivered.tolist() == ([[6, 0]] if reverse else [[0, 6]])
    assert result.source_drops.tolist() == ([[0, 6]] if reverse else [[6, 0]])
    assert result.outputs.edge_reservations.links[0, :, 0, 0].tolist() == (
        [6, 0] if reverse else [0, 6]
    )


def test_a_link_goes_to_the_tail_that_comes_first():
    net = Network(("s", "m", "a", "z"), (0, 1, 1), (1, 2, 3), (10, 10, 10), (1, 1, 1))
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("equal"), admission="none")
    rows = (
        Demand("first", 10, ng.Flow((0,), (3,)), mesh),
        Demand("second", 10, ng.Flow((0,), (2,)), mesh),
    )
    result = _place(net, rows)
    # The LSP to a takes all of s-m, and none is left for one to z.
    assert result.delivered.tolist() == [[0, 10]]
    assert result.edge_drops.tolist() == [[0, 0]]
    assert result.source_drops.tolist() == [[10, 0]]
    assert result.outputs.edge_reservations.links.sum() == 0


@pytest.mark.parametrize(
    ("admission", "delivered", "unassigned"),
    [
        ("controlled", 5, 0),
        ("none", 0, 10),
    ],
)
def test_reservation_design_follows_admission(admission, delivered, unassigned):
    net = Network(("s", "t"), (0,), (1,), (5,), (1,))
    mesh = ng.Mesh("gold", 1, ng.DistributedTE(), admission=admission)
    result = _place(net, (Demand("web", 10, ng.Flow((0,), (1,)), mesh),))
    assert result.delivered.tolist() == [[delivered]]
    assert result.source_drops.tolist() == [[unassigned]]
    assert result.outputs.edge_reservations.links[0, 0, 0, 0] == delivered


def test_only_the_failed_reservation_share_drops_at_the_source():
    net = Network(("s", "t"), (0,), (1,), (6,), (1,))
    mesh = ng.Mesh("gold", 2, ng.DistributedTE(), admission="none")
    result = _place(net, (Demand("web", 10, ng.Flow((0,), (1,)), mesh),))
    assert result.delivered.tolist() == [[5]]
    assert result.source_drops.tolist() == [[5]]
    assert result.edge_drops.tolist() == [[0]]
    assert [t.status for t in result.outputs.by_tunnel[0, 0]] == [
        "up",
        "insufficient_bandwidth",
    ]


def test_more_lsps_than_units_still_carry_every_unit():
    net = Network(("s", "t"), (0,), (1,), (10,), (1,))
    mesh = ng.Mesh("gold", 16, ng.CentralizedTE("optimized"))
    result = _place(net, (Demand("web", 10, ng.Flow((0,), (1,)), mesh),))
    assert result.delivered.tolist() == [[10]]
    ((pair,),) = [plan.pairs for plan in result.outputs.plan[0]]
    assert (pair.bandwidth, pair.tunnel_count, pair.tunnels_up) == (10, 16, 16)


def test_shared_widest_bound_counts_the_only_lsp_once():
    net = Network(("s", "t"), (0, 0), (1, 1), (5, 5), (1, 1))
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("equal"))
    result = _place(net, _rows(mesh, ng.Flow((0,), (1,)), (5, 5)))
    assert result.delivered.tolist() == [[3, 2]]


def test_overlapping_combined_tails_lay_the_common_set_once():
    net = Network(("S", "T0", "T1", "T2"), (0, 0, 0), (1, 2, 3), (1, 20, 1), (1, 1, 1))
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("equal"))
    result = _place(
        net,
        (
            Demand("a", 10, ng.Flow((0,), (1, 2)), mesh),
            Demand("b", 10, ng.Flow((0,), (2, 3)), mesh),
        ),
    )
    assert Counter(
        tail for _, tail, _, _ in _set(result.outputs.forwarding[0].programs)
    ) == {
        1: 1,
        2: 1,
        3: 1,
    }
    assert result.delivered.tolist() == [[10, 10]]
    assert result.outputs.loads.tolist() == [[[1, 0], [19, 0], [0, 0]]]


def test_the_second_controlled_pair_goes_around_a_link_that_the_first_takes():
    net = Network(
        ("s", "m", "a", "z"),
        (0, 1, 1, 0, 0),
        (1, 2, 3, 2, 3),
        (10, 10, 10, 10, 10),
        (1, 1, 1, 10, 10),
    )
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("equal"))
    result = _place(
        net,
        (
            Demand("a", 8, ng.Flow((0,), (2,)), mesh),
            Demand("b", 8, ng.Flow((0,), (3,)), mesh),
        ),
    )
    assert result.delivered.tolist() == [[8, 8]]
    assert result.outputs.loads.tolist() == [[[8, 0], [8, 0], [0, 0], [0, 0], [8, 0]]]


def test_wide_shared_offer_is_not_passed_as_one_native_controlled_request():
    net = Network(("s", "t"), (0,), (1,), (2**60,), (1,))
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("equal"))
    result = _place(net, _rows(mesh, ng.Flow((0,), (1,)), (2**61, 2**61)))
    assert result.delivered.tolist() == [[2**59, 2**59]]


def test_combined_tail_can_be_transit_for_another_lsp_in_the_same_claim():
    net = Network(("s", "a", "b"), (0, 0, 1), (1, 1, 2), (8, 9, 8), (1, 2, 1))
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("equal"))
    row = Demand("web", 17, ng.Flow((0,), (1, 2)), mesh)
    result = _place(net, (row,))
    assert result.delivered.tolist() == [[17]]
    forward = result.outputs.forwarding[0]
    (program,) = forward.programs
    assert {t.destination: t.hops for t in program.tunnels} == {
        1: (ng.DirectedLink(1, 0),),
        2: (ng.DirectedLink(0, 0), ng.DirectedLink(2, 1)),
    }
    # The two pieces use disjoint paths. Clipping one path needs no
    # sharing between pieces and must keep the original destination counts.
    replay = forward._run(
        cases=(ng.Case(capacities={0: 6}),), outputs=ng.Outputs(loads=True)
    )
    assert replay.delivered.tolist() == [[15]]
    assert replay.edge_drops.tolist() == [[2]]
    assert replay.outputs.loads.tolist() == [[[6, 0], [9, 0], [6, 0]]]


def test_shared_pool_by_source_keeps_declared_sources_in_installed_delivery():
    net = Network(("S0", "S1", "T"), (0, 1), (2, 2), (4, 4), (1, 1))
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("optimized"))
    demands = _rows(mesh, ng.Flow((0, 1), (2,)), (2, 2))
    prepared = ng_prepare(net, demands={"d": demands}, units=UnitsSettings(1))
    output = ng.Outputs(forwarding=True, by_source=True)
    result = PlacementQuery("d").run(prepared, workers=1, outputs=output)
    assert result.outputs.by_source.tolist() == [
        [(ng.SourceFlow(ng.PoolHead(0), None, 2, 2, 0, 0),)] * 2
    ]
    replay = result.outputs.forwarding[0]._run(outputs=ng.Outputs(by_source=True))
    assert replay.outputs.by_source.tolist() == [
        [
            (
                ng.SourceFlow(0, 2, 2, 2, 0, 0),
                ng.SourceFlow(1, 0, 0, 0, 0, 0),
            )
        ]
        * 2
    ]


def test_wide_shared_offer_is_forwarded_without_merging_native_injections():
    net = Network(("s", "t"), (0,), (1,), (2**60,), (1,))
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("equal"), admission="none")
    result = _place(net, _rows(mesh, ng.Flow((0,), (1,)), (2**61, 2**61)))
    assert result.admitted.tolist() == [[2**61, 2**61]]
    assert result.delivered.tolist() == [[2**59, 2**59]]
    assert result.edge_drops.tolist() == [[2**61 - 2**59] * 2]
    assert result.source_drops.tolist() == [[0, 0]]


def test_contended_combined_crossing_refuses_at_the_demand():
    net = Network(
        ("s", "m", "a", "b"),
        (0, 1, 1, 2),
        (1, 2, 2, 3),
        (30, 8, 9, 8),
        (1, 1, 2, 1),
    )
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("equal"))
    row = Demand("combine", 17, ng.Flow((0,), (2, 3)), mesh)
    peer = Demand("other", 10, ng.Flow((0,), (1,)), mesh)
    result = _place(net, (row, peer))
    assert result.delivered.tolist() == [[17, 10]]
    forward = result.outputs.forwarding[0]
    assert forward._run().delivered.tolist() == [[17, 10]]
    with pytest.raises(ng.InputError) as err:
        forward._run(cases=(ng.Case(capacities={0: 4}),))
    assert err.value.path == ("demands", "combine", "destinations")
    assert err.value.reason == (
        "mesh gold: an LSP to tail b passes tail a of the same combined destination. "
        "Replay cannot keep the combined claim on a congested direction. "
        "Ask for the tails as separate demands or exclude the crossing"
    )


def test_contention_beside_the_crossing_path_refuses_at_the_same_demand():
    net = Network(("m", "a", "b"), (0, 0, 1), (1, 1, 2), (8, 9, 8), (1, 2, 1))
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("equal"))
    row = Demand("combine", 15, ng.Flow((0,), (1, 2)), mesh)
    peer = Demand(
        "other",
        1,
        ng.Flow((0,), (1,)),
        ng.ForwardingModel(ng.ShortestPaths()),
        exclude=ng.Elements(links=(0,)),
    )
    forward = _place(net, (peer, row)).outputs.forwarding[0]
    paths = {
        tunnel.destination: tuple(hop.link for hop in tunnel.hops)
        for tunnel in forward.programs[1].tunnels
    }
    assert paths == {1: (1,), 2: (0, 2)}
    # `other` meets only the LSP to a, on link 1. The LSP to b passes a.
    with pytest.raises(ng.InputError, match="an LSP to tail b passes tail a") as err:
        forward._run(cases=(ng.Case(capacities={1: 2}),))
    assert err.value.path == ("demands", "combine", "destinations")


@pytest.mark.parametrize("extra", [0, 1])
def test_wide_uncontrolled_t1_design_refuses_at_the_set(extra):
    from fractions import Fraction

    net = Network(("s", "t", "other"), (0, 0), (1, 2), (8, 8), (1, 1))
    mesh = ng.Mesh("gold", 1, ng.DistributedTE(), admission="none")
    q = Fraction(1, 2)
    offer = 2**60
    # The largest representable aggregate is a valid setup attempt.
    valid = _rows(mesh, ng.Flow((0,), (1,)), (offer, offer - q))
    prepared = ng_prepare(net, demands={"d": valid}, units=UnitsSettings(q))
    result = PlacementQuery("d").run(prepared, workers=1)
    assert result.delivered.tolist() == [[0, 0]]
    assert result.source_drops.tolist() == [[2**61, 2**61 - 1]]

    wide = _rows(mesh, ng.Flow((0,), (1,)), (offer, offer + extra * q))
    prepared = ng_prepare(net, demands={"d": wide}, units=UnitsSettings(q))
    with pytest.raises(ng.UnitRangeError) as err:
        PlacementQuery("d").run(prepared, workers=1)
    assert err.value.path == ("meshes", "gold", "sources", "s", "tail", "t")
    assert err.value.q == q
    assert err.value.units == 2**62 + extra
    assert err.value.value == (2**62 + extra) * q
    assert err.value.reason == (
        f"reserving LSP set design reaches the units bound (2^62 units) "
        f"at {2**62 + extra} units. Reduce the offer or use a coarser resolution"
    )


def test_crossing_fragments_do_not_compete_if_one_is_lost_upstream():
    net = Network(
        ("s", "m1", "m2", "join", "a", "b"),
        (0, 1, 0, 2, 3, 4),
        (1, 3, 2, 3, 4, 5),
        (8, 8, 9, 9, 20, 8),
        (1, 1, 2, 2, 1, 1),
    )
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("equal"))
    row = Demand("combine", 17, ng.Flow((0,), (4, 5)), mesh)
    result = _place(net, (row,))
    assert result.delivered.tolist() == [[17]]
    forward = result.outputs.forwarding[0]
    # The eight units meant for b never reach join. The nine units meant
    # for a clip to four on the common direction without sharing it.
    replay = forward._run(
        cases=(ng.Case(capacities={0: 0, 4: 4}),), outputs=ng.Outputs(loads=True)
    )
    assert replay.delivered.tolist() == [[4]]
    assert replay.edge_drops.tolist() == [[13]]
    assert replay.outputs.loads.tolist() == [
        [[0, 0], [0, 0], [9, 0], [9, 0], [4, 0], [0, 0]]
    ]


@pytest.mark.parametrize("split", [False, True])
def test_ordinary_controller_and_t2_set_share_the_direct_link_by_turns(split):
    net = Network(("s", "m", "t"), (0, 0, 1), (2, 1, 2), ((10, 0),) * 3, (1, 1, 1))
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("equal"))
    flow = ng.Flow((0,), (2,))
    claimant = _rows(mesh, flow, (3, 3) if split else (6,))
    ordinary = Demand("z", 10, flow, ng.ForwardingModel(ng.CentralizedTE("optimized")))
    result = _place(net, (*claimant, ordinary))
    assert result.delivered.tolist() == ([[2, 2, 10]] if split else [[4, 10]])
    # On the 10-unit direct link, the 6-ask (or both 3-asks) gets 4,
    # and the 10-ask gets 6. Only the free controller can use the detour.
    assert result.outputs.edge_flows.links[0, -1].tolist() == [[6, 0], [4, 0], [4, 0]]
    assert result.outputs.edge_reservations.links.sum() == 0
    assert (
        result.outputs.forwarding[0]._run().delivered.tolist()
        == result.delivered.tolist()
    )


def test_combined_crossing_can_drop_all_traffic_on_a_shared_direction():
    net = Network(
        ("s", "m", "a", "b"),
        (0, 1, 1, 2),
        (1, 2, 2, 3),
        (30, 8, 9, 8),
        (1, 1, 2, 1),
    )
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("equal"))
    row = Demand("combine", 17, ng.Flow((0,), (2, 3)), mesh)
    result = _place(net, (row,))
    assert result.delivered.tolist() == [[17]]
    forward = result.outputs.forwarding[0]
    delivered = forward._run(
        cases=(ng.Case(capacities={0: 0}),), outputs=ng.Outputs(drops_by_edge=True)
    )
    assert delivered.delivered.tolist() == [[0]]
    assert delivered.source_drops.tolist() == [[0]]
    assert delivered.edge_drops.tolist() == [[17]]
    (loss,) = delivered.outputs.drops_by_edge[0, 0]
    assert (loss.edge, loss.units) == (ng.DirectedLink(0, 0), 17)


def test_max_scale_searches_a_shared_mesh_pair():
    net = Network(("s", "t"), (0,), (1,), (16,), (1,))
    mesh = ng.Mesh("gold", 16, ng.CentralizedTE("equal"))
    flow = ng.Flow((0,), (1,))
    claims = _rows(mesh, flow, (8, 8))
    prepared = ng_prepare(
        net,
        demands={"d": claims, "single": (Demand("one", 16, flow, mesh),)},
        units=UnitsSettings(1),
    )
    result = PlacementQuery("d").run(prepared, workers=1)
    assert result.delivered.tolist() == [[8, 8]]
    search = dict(up_to=1)
    (control,) = run_scale(MaxScaleQuery("single"), prepared, **search)
    assert control.scale == 1
    (declared,) = run_scale(
        MaxScaleQuery("d"),
        prepared,
        **search,
        outputs=ng.Outputs(plan=True),
    )
    assert declared.scale == 1 and declared.best.delivered.tolist() == [[8, 8]]
    # Both demands use the 16 LSPs of the pair, so each has their whole plan.
    first, second = declared.best.outputs.plan[0]
    assert first == second
    assert first.pairs == (ng.PairPlan(0, 1, 16, 16, 16, 16),)


@pytest.mark.parametrize(
    ("admission", "delivered"), [("controlled", [1, 0]), ("none", [1, 1])]
)
def test_alternate_tail_binding_keeps_the_earlier_cheaper_choice(admission, delivered):
    net = Network(("s", "cheap", "dear"), (0, 0), (1, 2), (1, 1), (1, 2))
    mesh = ng.Mesh("m", 1, ng.CentralizedTE("optimized"), admission=admission)
    rows = (
        Demand("a", 1, ng.Flow((0,), (1, 2)), mesh),
        Demand("b", 1, ng.Flow((0,), (1,)), mesh),
    )
    p = ng_prepare(net, demands={"d": rows}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(p, outputs=ng.Outputs(loads=True))
    assert result.delivered.tolist() == [delivered]
    assert result.outputs.loads.tolist() == [[[1, 0], [int(admission == "none"), 0]]]


def test_ordered_signaling_keeps_actual_holds_and_leaves_service_for_the_junior():
    net = Network(("s", "t"), (0,), (1,), (10,), (1,))
    flow = ng.Flow((0,), (1,))
    routing = ng.DistributedTE(min_unreserved_bandwidth=8)
    rows = (
        Demand("a", 5, flow, ng.Mesh("first", 1, routing), priority=0),
        Demand("b", 5, flow, ng.Mesh("second", 1, routing), priority=0),
        Demand("c", 3, flow, ng.ForwardingModel(ng.ShortestPaths()), priority=1),
    )
    result = _place(net, rows)
    # The second slot must see at least eight units at signaling. This caps
    # the first hold at two. The junior takes the remaining three service units.
    assert result.delivered.tolist() == [[2, 5, 3]]
    assert result.outputs.edge_reservations.links[0, :, 0, 0].tolist() == [2, 5, 0]
    assert result.outputs.loads.tolist() == [[[10, 0]]]
    assert [plan.total_reserved_bandwidth for plan in result.outputs.plan[0, :2]] == [
        2,
        5,
    ]
    assert result.outputs.forwarding[0]._run().delivered.tolist() == [[2, 5, 3]]


def test_unestablished_pool_keeps_its_logical_source_reading():
    net = Network(("s0", "s1", "t"), (0, 1), (2, 2), (1, 1), (1, 1))
    mesh = ng.Mesh("m", 16, ng.CentralizedTE("optimized"))
    demand = Demand("d", 10, ng.Flow((0, 1), (2,)), mesh)
    p = ng_prepare(net, demands={"d": (demand,)}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(
        p, cases=(ng.Case(links=(0, 1)),), outputs=ng.Outputs(by_source=True)
    )
    assert result.delivered.tolist() == [[0]]
    assert result.outputs.by_source.tolist() == [
        [(ng.SourceFlow(ng.PoolHead(0), None, 0, 0, 0, 0),)]
    ]


def test_senior_carried_service_does_not_spend_junior_reservable_bandwidth():
    net = Network(("s", "t"), (0,), (1,), (10,), (1,))
    flow = ng.Flow((0,), (1,))
    rows = (
        Demand("a", 4, flow, ng.ForwardingModel(ng.ShortestPaths()), priority=0),
        Demand(
            "b",
            5,
            flow,
            ng.Mesh("m", 1, ng.DistributedTE(min_unreserved_bandwidth=8)),
            priority=1,
        ),
    )
    result = _place(net, rows)
    # The junior enters with six units of service and ten reservable.
    # Treating six as both budgets would prevent its eight-unit threshold.
    assert result.delivered.tolist() == [[4, 5]]
    assert result.outputs.edge_reservations.links[0, :, 0, 0].tolist() == [0, 5]
    assert result.outputs.loads.tolist() == [[[9, 0]]]


def test_equal_heads_of_a_wide_design_report_their_own_share():
    net = Network(("s0", "s1", "t"), (0, 1), (2, 2), (9, 9), (1, 1))
    mesh = ng.Mesh("gold", 1, ng.CentralizedTE("equal"))
    ask = (1 << 62) - 1
    prep = ng_prepare(
        net,
        demands={
            "d": tuple(
                Demand(name, ask, ng.Flow((0, 1), (2,)), mesh) for name in "abcde"
            )
        },
        units=UnitsSettings(1),
    )
    result = PlacementQuery("d").run(prep, outputs=ng.Outputs(plan=True))
    # Each offer of 2^62 - 1 splits into 2^61 for s0 and 2^61 - 1 for s1.
    for plan in result.outputs.plan[0]:
        assert [(pair.head, pair.design_demand) for pair in plan.pairs] == [
            (0, 5 * (1 << 61)),
            (1, 5 * ((1 << 61) - 1)),
        ]
        assert plan.design_demand == 5 * ask


@pytest.mark.parametrize("output", ["plan", "forwarding", "cost_distribution"])
@pytest.mark.parametrize(
    ("last", "delivered"),
    [(1, [5, 4, 0]), ((1 << 62) - 1, [3, 3, 3])],
    ids=["64-bit", "wider"],
)
def test_wide_set_design_is_exact(output, last, delivered):
    net = Network(("s", "t"), (0,), (1,), (9,), (1,))
    mesh = ng.Mesh("gold", 1, ng.DistributedTE())
    ask = (1 << 62) - 1
    prep = ng_prepare(
        net,
        demands={
            "d": tuple(
                Demand(name, amount, ng.Flow((0,), (1,)), mesh)
                for name, amount in zip("abc", (ask, ask, last), strict=True)
            )
        },
        units=UnitsSettings(1),
    )
    result = PlacementQuery("d").run(prep, outputs=ng.Outputs(**{output: True}))
    assert result.delivered.tolist() == [delivered]
    if output == "plan":
        design = 2 * ask + last
        assert [p.design_demand for p in result.outputs.plan[0]] == [design] * 3
    elif output == "forwarding":
        assert result.outputs.forwarding[0]._run().delivered.tolist() == [delivered]
    else:
        assert [
            [(bin.physical_path_cost, bin.delivered_units) for bin in row.bins]
            for row in result.outputs.cost_distribution[0]
        ] == [[(1, units)] if units else [] for units in delivered]


@pytest.mark.parametrize("count", [3, 5])
def test_wide_design_reachability_respects_the_declared_support(count):
    net = Network(("a", "b", "t"), (0, 1), (2, 2), (9, 9), (1, 1))
    mesh = ng.Mesh(
        "gold",
        1,
        ng.CentralizedTE("equal", support="eligible"),
        supports={"eligible": (ng.DirectedLink(0, 0),)},
    )
    ask = (1 << 62) - 1
    prep = ng_prepare(
        net,
        demands={
            "d": tuple(
                Demand(name, ask, ng.Flow((0, 1), (2,)), mesh)
                for name in "abcde"[:count]
            )
        },
        units=UnitsSettings(1),
    )
    query = PlacementQuery("d")
    assert query.run(prep).delivered.sum() == 9
    result = query.run(prep, outputs=ng.Outputs(plan=True, forwarding=True))
    assert result.delivered.sum() == 9
    for plan in result.outputs.plan[0]:
        demand = {pair.head: pair.design_demand for pair in plan.pairs}
        assert demand[0] == count * ask


@pytest.mark.parametrize("names", [("m[2]", "m[10]", "t"), ("m[10]", "m[2]", "t")])
@pytest.mark.parametrize("admission", ["none", "controlled"])
def test_mesh_head_remainder_uses_typed_rank_in_both_node_orders(names, admission):
    first, second, tail = (names.index(name) for name in ("m[2]", "m[10]", "t"))
    net = Network(names, (first, second), (tail, tail), (1, 1), (1, 1))
    mesh = ng.Mesh("m", 1, ng.CentralizedTE("equal"), admission=admission)
    flows = ng.Flow((first, second), (tail,)), ng.Flow((first,), (tail,))
    rows = (
        Demand("senior", 1, flows[0], mesh, 0),
        Demand("junior", 1, flows[1], ng.ForwardingModel(ng.ShortestPaths()), 1),
    )
    prepared = ng_prepare(net, demands={"d": rows}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(
        prepared, outputs=ng.Outputs(edge_flows=True, by_source=True, forwarding=True)
    )
    (installed,) = result.outputs.forwarding
    replay = installed._run(outputs=ng.Outputs(edge_flows=True, by_source=True))
    for answer in (result, replay):
        assert answer.delivered.tolist() == [[1, 0]]
        assert answer.outputs.edge_flows.links[0, 0, :, 0].tolist() == [1, 0]
        used = [
            reading.source
            for reading in answer.outputs.by_source[0, 0]
            if reading.delivered
        ]
        assert used == [first]
        assert tuple(row.flow for row in answer.rows) == flows
