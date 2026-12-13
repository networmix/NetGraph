"""Evaluated tunnel plans and graph validation survive empty traffic selections."""

import netgraph_core as core
import pytest

import ngraph as ng
from ngraph import Case, DirectedLink, Flow
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.programs import dag_from_edges
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand, Unplaced
from tests.forwarding_inputs import declared
from tests.prepared import link_columns, prepare, prepare_network


def network(capacity_=100, sources=("a",), *, disabled=()):
    names = (*sources, *disabled, "t")
    return Network(
        names,
        *link_columns(
            tuple((i, len(names) - 1, capacity_, 1) for i in range(len(sources)))
        ),
    )


def t2(limit, up_to=False):
    return core.FlowPolicyConfig(
        routing=core.CentralizedTE(
            source_allocation=core.SourceAllocation.EQUAL,
            tunnel_count=core.TunnelCount(limit, up_to=up_to),
        ),
        admission=core.Admission.LOSSY,
    )


def program(p):
    graph = p._topology.graph
    edge = p._topology._edge_id_by_ref[DirectedLink(0, 0)]
    return core.ForwardingProgram.from_dag(
        graph,
        [p._topology.node_id_by_name["a"]],
        [p._topology.node_id_by_name["t"]],
        dag_from_edges(graph, [edge]),
    )


@pytest.mark.parametrize("discard", ["self_pair", "empty_selection", "filtered"])
@pytest.mark.parametrize(
    "model_kind", ["edge_weights", "source_weights", "support", "pinned", "valid"]
)
def test_discarded_demands_still_validate_materialized_models(discard, model_kind):
    n = network(disabled=("disabled",))
    p = prepare_network(n, excluded_nodes=(1,))
    if model_kind == "edge_weights":
        model = ng.ForwardingModel(
            ng.ShortestPaths(allocation="weighted", edge_weights="missing")
        )
        reason = "unknown weights"
    elif model_kind == "source_weights":
        model = ng.ForwardingModel(ng.CentralizedTE("weighted", source_weights={99: 1}))
        reason = "unknown physical node"
    elif model_kind == "support":
        model = ng.ForwardingModel(ng.CentralizedTE("equal", support="missing"))
        reason = "unknown support"
    elif model_kind == "pinned":
        model = ng.ForwardingModel(ng.PinnedRoutes(("missing",)))
        reason = "unknown route"
    else:
        model = ng.ForwardingModel(ng.ShortestPaths())
        reason = None
    d = (Demand("load|0", 7, Unplaced(discard), forwarding=model),)
    if reason is not None:
        with pytest.raises(ValueError, match=r"demands\.load\[0\].*" + reason):
            prepare(p.network, units=UnitsSettings(p.q), demands={"load": d})
        for steps in (
            [],
            [PlacementQuery("load")],
            [MaxScaleQuery("load")],
        ):
            with pytest.raises(ValueError, match=r"demands\.load\[0\].*" + reason):
                prepare(
                    n,
                    queries=steps,
                    demands={"load": d},
                    units=UnitsSettings(1),
                )
    else:
        p = prepare(p.network, units=UnitsSettings(p.q), demands={"load": d})
        resolved = p.rosters["load"]
        assert resolved._demands == ()
        assert resolved.accounting[0].declared == resolved.accounting[0].discarded == 7
        assert resolved.accounting[0].resolved == 0


def test_shared_demand_model_is_validated_once_before_resolution(monkeypatch):
    p = prepare(network(), units=UnitsSettings(1))
    config = ng.ForwardingModel(ng.ShortestPaths())
    d = tuple(
        Demand(str(i), 1, tree, forwarding=config)
        for i, tree in enumerate(
            (Unplaced("self_pair"), Flow((0,), (1,)), Unplaced("empty_selection"))
        )
    )
    original = core.evaluate_pairs
    calls = []

    def evaluate(graph, pairs, options, **kwargs):
        calls.append((tuple(pairs), options.eligibility.node_allowed().tolist()))
        return original(graph, pairs, options, **kwargs)

    monkeypatch.setattr(core, "evaluate_pairs", evaluate)
    p = prepare(p.network, units=UnitsSettings(p.q), demands={"d": d})
    resolved = p.rosters["d"]
    assert calls == [((), [False, False])]
    assert len(resolved._demands) == 1
    assert [a.discarded for a in resolved.accounting] == [1, 0, 1]


def test_support_and_failure_mask_intersect_in_capacity():
    p = prepare(network(sources=("a", "b")), units=UnitsSettings(1, 0.075))
    config = ng.Mesh(
        "support",
        1,
        ng.CentralizedTE("equal", support="chosen"),
        admission="none",
        supports={"chosen": tuple(DirectedLink(s, s) for s in (0, 1))},
    )
    failure = Case(links=(1,))
    a = CapacityQuery(
        (Flow((0, 1), (2,)),), declared(config), offer=10, design_demand=10
    ).run(p, cases=(Case(), failure), workers=1, outputs=ng.Outputs(plan=True))
    assert [plan.design_by_head for plan in a.outputs.plan[:, 0]] == [
        ((0, 5), (1, 5)),
        ((0, 10),),
    ]


@pytest.mark.parametrize("admission", [core.Admission.LOSSLESS, core.Admission.LOSSY])
@pytest.mark.parametrize(
    "routing",
    [
        core.DistributedTE(core.TunnelCount(2)),
        core.CentralizedTE(
            source_allocation=core.SourceAllocation.EQUAL,
            tunnel_count=core.TunnelCount(2, up_to=True),
        ),
    ],
)
def test_valid_discarded_tunnel_models_need_no_offer_or_design_question(
    admission, routing
):
    p = prepare(network(), units=UnitsSettings(1))
    d = (
        Demand(
            "d",
            7,
            Unplaced("self_pair"),
            forwarding=declared(
                core.FlowPolicyConfig(routing=routing, admission=admission)
            ),
        ),
    )
    p = prepare(p.network, units=UnitsSettings(p.q), demands={"d": d})
    resolved = p.rosters["d"]
    assert resolved._demands == ()
    assert resolved.accounting[0].declared == resolved.accounting[0].discarded == 7


def test_model_validation_accepts_unhashable_configs():
    class Unhashable(core.FlowPolicyConfig):
        __hash__ = None

    p = prepare(network(), units=UnitsSettings(1))
    valid = Unhashable(routing=core.ShortestPaths())
    d = (Demand("d", 1, Unplaced("self_pair"), forwarding=declared(valid)),)
    assert (
        prepare(p.network, units=UnitsSettings(p.q), demands={"d": d})
        .rosters["d"]
        .accounting[0]
        .discarded
        == 1
    )
