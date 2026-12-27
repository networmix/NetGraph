"""Failures in computed placement and in delivery of an installed forwarding."""

import netgraph_core as core
import pytest
from netlab_model import ForwardingFailure

import ngraph as ng
from ngraph.analysis import placement
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.controller.helpers import labels, physical_case
from tests.placement_fixture import network_of
from tests.prepared import prepare as ng_prepare

PERIOD_2 = "lossy forwarding iteration entered a period-2 cycle"
ROUND_LIMIT = (
    "lossy forwarding iteration did not reach a fixed point within the round limit"
)


def not_settled(links, rounds=None):
    """The outcome of a case where these links lose traffic for each other."""
    why = (
        "the rounds of the loss rule alternate between states"
        if rounds is None
        else f"{rounds} rounds of the loss rule were not enough"
    )
    return ForwardingFailure(
        "loss_iteration",
        f"capacity sharing did not settle at priority 0 on links {links}. What each of "
        f"them loses depends on the others, and {why}. Try another `resolution`",
    )


E80 = (
    ("S", "A", 50, 1),
    ("S", "B", 50, 1),
    ("A", "M", 50, 1),
    ("B", "M", 50, 1),
    ("M", "T", 80, 1),
)
ECMP = ng.ForwardingModel(ng.ShortestPaths())


def physical(links):
    net = network_of(links)
    return Network(
        net.node_names,
        net.link_source,
        net.link_target,
        tuple(map(tuple, net.link_capacity)),
        tuple(map(tuple, net.link_metric)),
        node_local_repair=(False,) * len(net.node_names),
        node_switchover=(False,) * len(net.node_names),
    )


def roster(links, specs):
    net = physical(links)
    by_name = {name: index for index, name in enumerate(net.node_names)}
    rows = tuple(
        Demand(
            name,
            rate,
            ng.Flow(tuple(by_name[s] for s in sources), (by_name[target],)),
            model,
            priority,
        )
        for name, sources, target, rate, model, priority in specs
    )
    return ng_prepare(net, demands={"d": rows}, units=UnitsSettings(1))


def e80(*, zero=None):
    rows = [("e", ("S",), "T", 100, ECMP, 0)]
    if zero is not None:
        rows.append(("z", ("S",), "T", zero, ECMP, 0))
    return roster(E80, rows)


def install(prep, scale=1, **readings):
    return PlacementQuery("d", scale).run(
        prep, outputs=ng.Outputs(forwarding=True, **readings)
    )


def drops(prep, result, c=0, r=0):
    return {
        (
            labels(prep.network)[item.edge.link],
            prep.network.node_names[item.edge.from_],
        ): item.units
        for item in result.outputs.drops_by_edge[c, r]
    }


def test_stale_forwards_the_baseline_admitted_total_against_the_declared_reference():
    p = e80()
    cut = physical_case(p, links=("A|M|0",))
    source = install(p)
    assert source.delivered.tolist() == [[80]]
    result = source.outputs.forwarding[0]._run(
        cases=(cut,),
        outputs=ng.Outputs(drops_by_edge=True),
    )
    assert result.reference.tolist() == [100]
    assert result.requested.tolist() == result.admitted.tolist() == [[80]]
    assert result.delivered.tolist() == [[40]]
    assert drops(p, result) == {("A|M|0", "A"): 40}
    computed = PlacementQuery("d").run(p, cases=(cut,))
    assert computed.delivered.tolist() == [[50]]
    assert (computed.requested - computed.admitted).tolist() == [[50]]
    assert source.outputs.forwarding[0]._run().delivered.tolist() == [[80]]


def test_a_baseline_that_admitted_nothing_replays_zero():
    p = roster(
        (("A", "B", 10, 1), ("C", "T", 10, 1)), [("d", ("A",), "T", 100, ECMP, 0)]
    )
    source = install(p)
    assert source.admitted.tolist() == [[0]]
    assert source.termination.tolist() == [[ng.Termination.NO_ROUTE]]
    delivered = source.outputs.forwarding[0]._run()
    assert delivered.reference.tolist() == [100]
    assert delivered.requested.tolist() == delivered.delivered.tolist() == [[0]]
    assert delivered.admitted.tolist() == [[0]]
    assert delivered.termination.tolist() == [[ng.Termination.NO_ROUTE]]


def test_stale_black_holes_a_failed_source_with_its_own_share():
    p = roster(
        (("A", "T", 10, 1), ("B", "T", 10, 1)), [("d", ("A", "B"), "T", 10, ECMP, 0)]
    )
    case = physical_case(p, nodes=("A",))
    source = install(p)
    delivered = source.outputs.forwarding[0]._run(
        cases=(case,), outputs=ng.Outputs(by_source=True)
    )
    assert delivered.requested.tolist() == [[10]]
    assert delivered.delivered.tolist() == [[5]]
    assert delivered.source_drops.tolist() == [[5]]
    assert [row.admitted for row in delivered.outputs.by_source[0, 0]] == [5, 5]
    assert PlacementQuery("d").run(p, cases=(case,)).delivered.tolist() == [[10]]


@pytest.mark.parametrize("priorities,healthy", [((0, 1), [10, 0]), ((0, 0), [5, 5])])
def test_stale_relief_is_native_forwarding_not_baseline_subtraction(
    priorities, healthy
):
    none = ng.ForwardingModel(ng.ShortestPaths(), admission="none")
    p = roster(
        (("U", "M", 10, 1), ("V", "M", 10, 1), ("M", "T", 10, 1)),
        [
            ("a", ("U",), "T", 10, none, priorities[0]),
            ("b", ("V",), "T", 10, none, priorities[1]),
        ],
    )
    source = install(p)
    assert source.delivered.tolist() == [healthy]
    case = physical_case(p, links=("U|M|0",))
    replay = source.outputs.forwarding[0]._run(
        cases=(case,), outputs=ng.Outputs(drops_by_edge=True)
    )
    assert replay.delivered.tolist() == [[0, 10]]
    assert drops(p, replay) == {("U|M|0", "U"): 10}
    assert not drops(p, replay, r=1)


def test_stale_pooled_remainder_splits_the_traffic_that_arrives():
    p = roster(
        (("U", "M", 1, 1), ("V", "M", 1, 1), ("M", "T", 1, 1), ("M", "T", 1, 1)),
        [("d", ("U", "V"), "T", 2, ECMP, 0)],
    )
    source = install(p, loads=True)
    assert source.delivered.tolist() == [[2]]
    cut = physical_case(p, links=("U|M|0", "M|T|1"))
    replay = source.outputs.forwarding[0]._run(
        cases=(cut,), outputs=ng.Outputs(drops_by_edge=True, loads=True)
    )
    assert replay.delivered.tolist() == [[1]]
    assert drops(p, replay) == {("U|M|0", "U"): 1}
    expected = {"M|T|0": 1, "M|T|1": 0, "U|M|0": 0, "V|M|0": 1}
    assert (
        dict(zip(labels(p.network), replay.outputs.loads[0, :, 0], strict=True))
        == expected
    )


def test_replay_rows_book_no_holds_and_carry_no_plan():
    mesh = ng.Mesh("te", 1, ng.DistributedTE())
    p = roster((("S", "T", 10, 1),), [("d", ("S",), "T", 10, mesh, 0)])
    source = install(p, plan=True, edge_reservations=True)
    assert source.outputs.plan[0, 0].total_reserved_bandwidth == 10
    assert source.outputs.edge_reservations.links.tolist() == [[[[10, 0]]]]
    replay = source.outputs.forwarding[0]._run(
        outputs=ng.Outputs(plan=True, edge_reservations=True)
    )
    assert replay.delivered.tolist() == [[10]]
    assert replay.outputs.plan[0, 0] == ng.Unavailable("inapplicable")
    assert not replay.outputs.edge_reservations.links.any()


def crossing(route_names, offer):
    links = (
        ("H", "P", 10),
        ("P", "Q", 1),
        ("Q", "R", 10),
        ("R", "S", 2),
        ("S", "D", 10),
        ("H", "R", 10),
        ("S", "P", 10),
        ("Q", "D", 10),
        ("H", "W", 10),
        ("W", "P", 9),
    )
    net = physical(tuple((*record, 1) for record in links))
    ids = {name: i for i, name in enumerate(net.node_names)}
    paths = {
        "one": ("H", "P", "Q", "R", "S", "D"),
        "two": ("H", "R", "S", "P", "Q", "D"),
        "three": ("H", "W", "P", "Q", "D"),
    }
    policy = ng.ForwardingModel(
        ng.PinnedRoutes(tuple(route_names)),
        admission="none",
        routes={
            name: ng.RouteSpec(
                nodes=tuple(ids[node] for node in paths[name]),
                weight=1 if name == "one" else 2,
            )
            for name in route_names
        },
    )
    demand = Demand("d", offer, ng.Flow((ids["H"],), (ids["D"],)), policy)
    return ng_prepare(net, demands={"d": (demand,)}, units=UnitsSettings(1))


def test_a_loss_iteration_outcome_is_local_to_the_installed_delivery_case():
    p = crossing(("one", "two", "three"), 5)
    source = install(p)
    assert source.delivered.tolist() == [[1]]
    f = source.outputs.forwarding[0]
    cases = (physical_case(p, links=("W|P|0",)), ng.Case())
    kept = f._run(cases=cases, outputs=ng.Outputs(by_source=True))
    assert kept.failures == {0: not_settled("3 from P, 6 from R")}
    assert kept.failed.tolist() == [True, False]
    assert kept.delivered.tolist() == [[0], [1]]
    assert kept.termination[0, 0] == ng.Termination.NOT_RUN
    assert kept.outputs.by_source[0, 0] == ng.Unavailable("failed")


def test_a_failed_source_case_has_no_installation_but_other_cases_answer():
    p = crossing(("one", "two"), 1)
    failure = physical_case(p, links=("P|Q|0",))
    result = PlacementQuery("d", 3).run(
        p, cases=(ng.Case(), failure), outputs=ng.Outputs(forwarding=True)
    )
    assert result.failures == {0: not_settled("3 from P, 6 from R")}
    assert result.outputs.forwarding[0] == ng.Unavailable("failed")
    assert result.delivered.tolist() == [[0], [0]]
    assert result.source_drops.tolist() == [[0], [3]]
    assert isinstance(result.outputs.forwarding[1], ng.Forwarding)


def test_only_the_native_convergence_error_is_a_case_outcome(monkeypatch):
    p = e80()
    f = install(p).outputs.forwarding[0]

    for exc in (
        RuntimeError("lossy forwarding fixed-point verification failed"),
        ValueError("another native refusal"),
        ValueError(PERIOD_2),
        ValueError(ROUND_LIMIT),
    ):

        def fail(*args, error=exc, **kwargs):
            raise error

        with monkeypatch.context() as patch:
            patch.setattr(core, "replay_forwarding", fail)
            with pytest.raises(type(exc)) as failure:
                f._run()
            assert failure.value is exc

    for message, reason, rounds in (
        (PERIOD_2, "round-limit", 0),
        (ROUND_LIMIT, "period-2", None),
    ):
        error = core.ForwardingConvergenceError(message)
        error.edges = ()
        error.reason = reason

        def exhausted(*args, error=error, **kwargs):
            raise error

        with monkeypatch.context() as patch:
            patch.setattr(core, "replay_forwarding", exhausted)
            assert f._run().failures == {0: not_settled("", rounds)}
    assert f._run().delivered.tolist() == [[80]]


def test_workers_give_the_same_rows_and_the_lowest_failing_case(monkeypatch):
    p = e80()
    cases = (
        ng.Case(),
        *(ng.Case(links=(i,)) for i in range(len(p.network.link_source))),
    )
    q = PlacementQuery("d")
    opts = ng.Outputs(drops_by_edge=True)
    one = q.run(p, cases=cases, workers=1, outputs=opts)
    four = q.run(p, cases=cases, workers=4, outputs=opts)
    assert one.delivered.tolist() == four.delivered.tolist()
    assert one.outputs.drops_by_edge.tolist() == four.outputs.drops_by_edge.tolist()
    original = placement._compute_case

    def failing(work, roster, topology, job, **kwargs):
        if job.record.id in {"case-000002", "case-000003"}:
            raise ValueError(f"planted in {job.record.id}")
        return original(work, roster, topology, job, **kwargs)

    monkeypatch.setattr(placement, "_compute_case", failing)
    with pytest.raises(ValueError, match="planted in case-000002"):
        q.run(p, cases=cases, workers=4)


def test_cost_distributions_belong_to_computed_rows_only():
    p = e80()
    a = install(p, cost_distribution=True)
    assert (
        sum(bin.delivered_units for bin in a.outputs.cost_distribution[0, 0].bins) == 80
    )
    installed = a.outputs.forwarding[0]
    assert installed._run().delivered.tolist() == [[80]]
    with pytest.raises(ng.InputError) as failure:
        installed._run(outputs=ng.Outputs(cost_distribution=True))
    assert failure.value.path == ("outputs", "cost_distribution")
    assert failure.value.reason == (
        "installed forwarding replay does not expose final path attribution"
    )


def test_a_zero_offer_changes_no_other_output():
    for use_forwarding in (False, True):
        got = []
        for p in (e80(), e80(zero=0)):
            case = physical_case(p, links=("A|M|0",))
            opts = ng.Outputs(drops_by_edge=True, loads=True)
            result = (
                install(p).outputs.forwarding[0]._run(cases=(case,), outputs=opts)
                if use_forwarding
                else PlacementQuery("d").run(p, cases=(case,), outputs=opts)
            )
            got.append(
                (
                    result.delivered[0, 0],
                    result.admitted[0, 0],
                    result.outputs.drops_by_edge[0, 0],
                    result.outputs.loads.tolist(),
                )
            )
            if len(result.rows) == 2:
                assert result.delivered[0, 1] == 0
        assert got[0] == got[1]


def test_every_link_failed():
    p = e80()
    case = ng.Case(links=tuple(range(len(p.network.link_source))))
    source = install(p)
    computed = PlacementQuery("d").run(p, cases=(case,))
    replayed = source.outputs.forwarding[0]._run(
        cases=(case,), outputs=ng.Outputs(drops_by_edge=True)
    )
    assert computed.admitted.tolist() == [[0]] and computed.termination.tolist() == [
        [ng.Termination.NO_ROUTE]
    ]
    assert replayed.delivered.tolist() == [[0]] and replayed.source_drops.tolist() == [
        [0]
    ]
    assert drops(p, replayed) == {("S|A|0", "S"): 40, ("S|B|0", "S"): 40}


def test_an_interior_node_failure_drops_on_the_links_entering_it():
    p = e80()
    case = physical_case(p, nodes=("M",))
    source = install(p)
    computed = PlacementQuery("d").run(p, cases=(case,))
    replayed = source.outputs.forwarding[0]._run(
        cases=(case,), outputs=ng.Outputs(drops_by_edge=True)
    )
    assert computed.admitted.tolist() == [[0]]
    assert replayed.delivered.tolist() == [[0]]
    assert drops(p, replayed) == {("A|M|0", "A"): 40, ("B|M|0", "B"): 40}


def test_a_zero_matrix_reports_every_case():
    p = roster(E80, ())
    a = install(p)
    assert a.delivered.shape == (1, 0)
    replayed = a.outputs.forwarding[0]._run(cases=(ng.Case(), ng.Case(links=(0,))))
    assert replayed.delivered.shape == (2, 0)
    cases = (ng.Case(links=(0,)), ng.Case(), ng.Case(links=(0,)))
    zero = roster(E80, (("zero", ("S",), "T", 0, ECMP, 0),))
    measured = PlacementQuery("d").run(zero, cases=cases, workers=2)
    assert measured.cases == cases
    assert measured.delivered.tolist() == [[0], [0], [0]]
    assert measured.requested.tolist() == [[0], [0], [0]]


def test_a_pool_replays_its_tunnels_through_its_own_attachments():
    mesh = ng.Mesh("te-16", 16, ng.CentralizedTE("optimized", prefer_headroom=True))
    prep = roster(
        (("S1", "T", 10, 1), ("S2", "T", 10, 1)),
        (("p", ("S1", "S2"), "T", 20, mesh, 0),),
    )
    source = install(prep, by_tunnel=True)
    (forwarding,) = source.outputs.forwarding
    s1 = list(prep.network.node_names).index("S1")
    from_failed_head = {
        entry.entry_id
        for entry in forwarding.programs[0].tunnels
        if entry.hops and ng.SyntheticIngress(0, s1) in entry.hops
    }
    assigned = sum(
        entry.assigned
        for entry in source.outputs.by_tunnel[0, 0]
        if entry.entry_id in from_failed_head
    )
    assert assigned == 10
    assert source.admitted.tolist() == [[20]]
    cut = physical_case(prep, nodes=("S1",))
    delivery = forwarding._run(cases=(cut,), outputs=ng.Outputs(drops_by_edge=True))
    assert delivery.requested.tolist() == [[20]]
    assert delivery.delivered.tolist() == [[10]]
    # The missing attachment is a source loss, not a physical edge loss.
    assert delivery.source_drops.tolist() == [[10]]
    assert delivery.edge_drops.tolist() == [[0]]
    assert delivery.outputs.drops_by_edge[0, 0] == ()


@pytest.mark.parametrize("routing", [ng.DistributedTE(), ng.CentralizedTE("equal")])
def test_tunnel_repair_keeps_a_reachable_heads_share(routing):
    prep = roster(
        (("A", "t", 10, 1), ("B", "t", 10, 1), ("A", "X", 10, 5), ("X", "t", 10, 5)),
        (("d", ("A", "B"), "t", 20, ng.Mesh("m", 1, routing), 0),),
    )
    cut = physical_case(prep, links=("A|t|0",))
    computed = PlacementQuery("d").run(prep, cases=(cut,))
    assert computed.delivered.tolist() == [[20]]
    kept = (
        install(prep)
        .outputs.forwarding[0]
        ._run(cases=(cut,), outputs=ng.Outputs(drops_by_edge=True))
    )
    assert kept.delivered.tolist() == [[10]]
    assert drops(prep, kept) == {("A|t|0", "A"): 10}
