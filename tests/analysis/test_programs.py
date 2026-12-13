"""Explicit routes use native validation, ordered duplicates and physical labels."""

import netgraph_core as ngc
import pytest

from ngraph import DirectedLink, Flow, ForwardingModel, InputError
from ngraph.analysis.placement import policy_roster, remove_policies, replace_matrix
from ngraph.analysis.programs import compile_named, pinned_config, support_dag
from ngraph.analysis.units import UnitsSettings
from ngraph.model.demand import (
    Demand,
    PinnedRoutes,
    RouteSpec,
    ShortestPaths,
    Unplaced,
)
from ngraph.results import Endpoints, ResolvedDemand
from tests.placement_fixture import network_of
from tests.prepared import prepare


@pytest.mark.parametrize(
    "invalid,valid,message",
    [
        (
            lambda: ForwardingModel(ShortestPaths(), supports={"s": ("edge",)}),
            lambda: ForwardingModel(
                ShortestPaths(), supports={"s": (DirectedLink(0, 0),)}
            ),
            r"supports.s\[0\]",
        ),
        (
            lambda: ForwardingModel(ShortestPaths(), weights={"w": ("entry",)}),
            lambda: ForwardingModel(ShortestPaths(), weights={"w": ()}),
            r"weights.w\[0\]",
        ),
        (
            lambda: RouteSpec(nodes="abt"),
            lambda: RouteSpec(nodes=(0, 1, 2)),
            r"^nodes: expected a collection",
        ),
        (
            lambda: PinnedRoutes("route"),
            lambda: PinnedRoutes(("route",)),
            r"^routes: expected a collection",
        ),
        (
            lambda: PinnedRoutes(({},)),
            lambda: PinnedRoutes(("route",)),
            r"^routes\[0\]: expected text",
        ),
    ],
)
def test_declaration_members_refuse_wrong_shapes_and_own_legal_sequences(
    invalid, valid, message
):
    with pytest.raises((ValueError, TypeError), match=message):
        invalid()
    assert valid() is not None


def network(*, extra=()):
    return network_of(
        (
            ("a", "b", 2, 1),
            ("a", "b", 3, 4),
            ("b", "t", 2, 2),
            ("a", "t", 3, 5),
            *extra,
        )
    )


def test_node_path_chooses_cheapest_member_explicit_selects_other_and_reverse():
    t = prepare(network(), units=UnitsSettings(1))._topology
    routes = compile_named(
        t,
        routes={
            "cheap": RouteSpec(nodes=(0, 1, 2)),
            "other": RouteSpec(links=(1, 3)),
            "back": RouteSpec(head=1, links=(0,)),
        },
    ).routes
    cheap, other, reverse = routes["cheap"], routes["other"], routes["back"]
    assert cheap.route.cost() == 3
    assert other.route.cost() == 6
    assert reverse.route.source() == t.node_id_by_name["b"]
    assert reverse.route.destination() == t.node_id_by_name["a"]


def test_duplicates_remain_separate_and_invalid_zero_weight_route_is_validated():
    t = prepare(network(), units=UnitsSettings(1))._topology
    endpoints = Endpoints(("a",), ("t",))
    route = RouteSpec(nodes=(0, 1, 2))
    config = pinned_config(
        t,
        endpoints,
        PinnedRoutes(("one", "one")),
        compile_named(t, routes={"one": route}),
        ngc.Admission.LOSSLESS,
    )
    assert [entry.entry_id for entry in config.routing.program.tunnels] == [0, 1]
    with pytest.raises(ValueError, match="ends|destination"):
        pinned_config(
            t,
            endpoints,
            PinnedRoutes(("bad",)),
            compile_named(t, routes={"bad": RouteSpec(nodes=(0, 1), weight=0)}),
            ngc.Admission.LOSSLESS,
        )
    assert len(config.routing.program.tunnels) == 2


def test_empty_cycle_duplicate_supports_and_explicit_weighted_dag():
    t = prepare(network(), units=UnitsSettings(1))._topology
    refs = (DirectedLink(0, 0), DirectedLink(3, 1))
    dag = support_dag(t, refs, "dag")
    assert set(dag.via_edges()) == {t._edge_id_by_ref[ref] for ref in refs}
    with pytest.raises(ValueError, match="duplicate"):
        support_dag(t, refs + refs, "duplicate")
    with pytest.raises(ValueError, match="cycle|acyclic"):
        support_dag(t, (refs[0], DirectedLink(0, 1)), "cycle")
    weights = tuple((ref, 1) for ref in refs)
    config = pinned_config(
        t,
        Endpoints(("a",), ("t",)),
        PinnedRoutes(
            ("dag",),
            allocation="weighted",
            edge_weights="w",
        ),
        compile_named(
            t,
            routes={"dag": RouteSpec(head=0, support="s")},
            supports={"s": refs},
            weights={"w": weights},
        ),
        ngc.Admission.LOSSLESS,
    )
    assert isinstance(config.routing, ngc.Pinned)

    bad = (refs[0], DirectedLink(3, 0))
    path = ("demands", "d", 0, "forwarding")
    for declarations, suffix in (
        ({"supports": {"s": bad}}, ("supports", "s", 1)),
        (
            {"weights": {"w": tuple((ref, 1) for ref in bad)}},
            ("weights", "w", 1, 0),
        ),
    ):
        with pytest.raises(InputError) as found:
            compile_named(t, path=path, **declarations)
        assert found.value.path == (*path, *suffix, "from_")
        assert found.value.value == 0


def test_ordered_full_replace_one_persistent_ledger_and_cleanup():
    t = prepare(network(), units=UnitsSettings(1))._topology
    config = ngc.FlowPolicyConfig(
        routing=ngc.CentralizedTE(source_allocation=ngc.SourceAllocation.OPTIMIZED)
    )
    demands = tuple(
        ResolvedDemand(
            str(i),
            str(i),
            Endpoints(("a",), ("t",)),
            0,
            i,
            volume,
            config,
            None,
            ((t.node_id_by_name["a"],), (t.node_id_by_name["t"],)),
        )
        for i, volume in enumerate((4, 3))
    )
    ledger, policies = policy_roster(t, demands, t.disabled)
    outputs = ngc.OutputOptions(edge_flows=True, min_cut=True)
    try:
        first = replace_matrix(ledger, policies, (4, 3), outputs)
        assert [r.delivered for r in first] == [4, 1]
        assert [r.total_cost for r in first] == [16, 5]
        assert sum(ledger.carried()) == 7
        middle = replace_matrix(ledger, policies, (1, 1), outputs)
        assert [r.delivered for r in middle] == [1, 1]
        again = replace_matrix(ledger, policies, (4, 3), outputs)
        assert [r.delivered for r in again] == [4, 1]
        assert [r.edge_flows.tolist() for r in again] == [
            r.edge_flows.tolist() for r in first
        ]
    finally:
        remove_policies(policies)
    assert not ledger.carried().any()
    assert first[0].delivered == 4 and first[0].total_cost == 16


def test_named_program_values_compile_once_per_graph_and_unused_references_validate(
    monkeypatch,
):
    import ngraph.analysis.programs as programs

    counts = {"support": 0, "weights": 0}
    supports = []
    original_dag, original_weights = programs.support_dag, programs.explicit_weights

    def dag(*args):
        counts["support"] += 1
        result = original_dag(*args)
        supports.append(result)
        return result

    def vector(*args):
        counts["weights"] += 1
        return original_weights(*args)

    monkeypatch.setattr(programs, "support_dag", dag)
    monkeypatch.setattr(programs, "explicit_weights", vector)
    model = network()
    refs = (DirectedLink(0, 0), DirectedLink(3, 1))
    routing = PinnedRoutes(
        ("route",),
        allocation="weighted",
        edge_weights="w",
    )
    declaration = ForwardingModel(
        routing,
        supports={"dag": refs},
        routes={"route": RouteSpec(head=0, support="dag")},
        weights={"w": tuple((ref, 1) for ref in refs)},
    )

    def bind(declaration):
        demands = tuple(
            Demand(str(i), 1, Flow((0,), (2,)), forwarding=declaration)
            for i in range(3)
        )
        return prepare(model, demands={"x": demands}, units=UnitsSettings(1))

    prepared = bind(declaration)
    assert counts == {"support": 1, "weights": 1}
    assert len(prepared.rosters["x"]._demands) == 3
    bad = ForwardingModel(routing, supports={"unused": (DirectedLink(99, 0),)})
    with pytest.raises(ValueError, match="supports.unused.*unknown"):
        bind(bad)

    again = bind(declaration)
    assert supports[0].graph_uid() == prepared._topology.graph.uid()
    assert supports[-1].graph_uid() == again._topology.graph.uid()
    assert supports[0].graph_uid() != supports[-1].graph_uid()


def test_fully_discarded_named_pinned_demand_validates_without_fake_endpoints():
    model = ForwardingModel(
        PinnedRoutes(("route",)), routes={"route": RouteSpec(nodes=(0, 1, 2))}
    )
    demand = Demand("d", 7, Unplaced("self_pair"), forwarding=model)
    prepared = prepare(network(), demands={"x": (demand,)}, units=UnitsSettings(1))
    resolved = prepared.rosters["x"]
    assert resolved._demands == ()
    assert resolved.accounting[0].declared == resolved.accounting[0].discarded == 7
    assert resolved.accounting[0].resolved == 0
    assert resolved._expansion_template[0].policy.routing.routes == ("route",)


def test_node_routes_share_one_hop_index_of_cheapest_enabled_hops(monkeypatch):
    from ngraph.analysis import programs

    calls = []
    original = programs.hop_index

    def counted(topology):
        calls.append(topology)
        return original(topology)

    monkeypatch.setattr(programs, "hop_index", counted)
    model = network(extra=(("a", "b", 5, 1),))
    t = prepare(model, units=UnitsSettings(1))._topology
    routes = compile_named(
        t,
        routes={
            name: RouteSpec(nodes=nodes)
            for name, nodes in (
                ("one", (0, 1, 2)),
                ("two", (1, 2)),
                ("three", (0, 2)),
            )
        },
    ).routes
    assert calls == [t]
    # Of the two cost-1 parallel links a->b, the lower link id is the hop.
    (first, second) = routes["one"].route.hops()
    assert [t.edge_refs[edge] for edge in (*first, *second)] == [
        DirectedLink(0, 0),
        DirectedLink(4, 1),
    ]
    edges_only = {"e": RouteSpec(head=0, links=(3,))}
    assert compile_named(t, routes=edges_only).routes["e"].route.cost() == 5
    assert calls == [t]
