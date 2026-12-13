"""Exercise the typed query options on physical and pool-augmented graphs."""

from itertools import product

import netgraph_core as ngc
import pytest

import ngraph as t3api
from ngraph import Case, Flow, Outputs
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import declared
from tests.prepared import prepare

SINGLE = (Flow((0,), (2,)),)
COMBINED = (Flow((0, 1), (2,)),)
PAIRWISE = (Flow((0,), (2,)), Flow((1,), (2,)))
SHARED = (Flow((0, 1), (2,)),)
CASE_BATCHES = ((Case(),), (Case(), Case(links=(2,))))
FLAGS = (False, True)
OUTPUTS = (
    ngc.OutputOptions(),
    ngc.OutputOptions(
        edge_flows=True,
        residual=True,
        edge_reservations=True,
        saturated_boundary_edges=True,
        min_cut=True,
        program=True,
        by_source=True,
    ),
)
ECMP = ngc.FlowPolicyConfig(routing=ngc.ShortestPaths())
LOSSY = ngc.FlowPolicyConfig(routing=ngc.ShortestPaths(), admission=ngc.Admission.LOSSY)
OPTIMIZED = ngc.FlowPolicyConfig(
    routing=ngc.CentralizedTE(source_allocation=ngc.SourceAllocation.OPTIMIZED),
)


def tunnel_model(count, admission=ngc.Admission.LOSSLESS):
    return ngc.FlowPolicyConfig(
        routing=ngc.CentralizedTE(
            source_allocation=ngc.SourceAllocation.EQUAL,
            tunnel_count=ngc.TunnelCount(count),
        ),
        admission=admission,
    )


@pytest.fixture(params=("plain", "pooled"))
def prepared(request):
    network = Network(("A", "B", "T"), (0, 0, 1), (2, 1, 2), (5, 4, 8), (1, 1, 1))
    demands = {
        "load": (
            Demand(
                "load",
                4,
                Flow((0,), (2,)),
                forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
            ),
        ),
        "te": (
            Demand("te", 4, Flow((0,), (2,)), forwarding=declared(tunnel_model(16))),
        ),
    }
    queries = ()
    if request.param == "pooled":
        demands["pool"] = (
            Demand(
                "pool",
                4,
                Flow((0, 1), (2,)),
                forwarding=t3api.Mesh(
                    "te-16", 16, t3api.CentralizedTE("optimized", prefer_headroom=True)
                ),
            ),
        )
        queries = (PlacementQuery("pool", scale=2.5),)
    result = prepare(network, demands=demands, queries=queries, units=UnitsSettings(1))
    assert result._topology.graph.num_nodes() == 3
    if request.param == "pooled":
        assert result.rosters["pool"]._topology.graph.num_nodes() == 4
    return result


def excluded_node(prepared):
    return 1


@pytest.mark.timeout(120)
def test_capacity_options(prepared):
    for pairs, offer, cases, outputs, costs, details, workers in product(
        (COMBINED, PAIRWISE),
        (None, 3),
        CASE_BATCHES,
        OUTPUTS,
        FLAGS,
        FLAGS,
        (1, 2),
    ):
        question = CapacityQuery(pairs, declared(ECMP), offer=offer)
        selected = Outputs(
            edge_flows=outputs.edge_flows,
            residual=outputs.residual,
            edge_reservations=outputs.edge_reservations,
            saturated_boundary_edges=outputs.saturated_boundary_edges,
            min_cut=outputs.min_cut,
            by_source=outputs.by_source or details,
            forwarding=outputs.program,
            cost_distribution=costs,
            by_tunnel=details,
            plan=details,
            calls=details,
            drops_by_edge=details,
        )
        result = question.run(prepared, cases=cases, workers=workers, outputs=selected)
        assert result.cases == cases and result.rows == pairs
        assert result.delivered.shape == (len(cases), len(pairs))
        assert result.workers == workers
        for field in selected.__dataclass_fields__.keys() - {"reference_cost"}:
            assert (getattr(result.outputs, field) is not None) is getattr(
                selected, field
            )

    model = tunnel_model(2)
    result = CapacityQuery(SINGLE, declared(model), offer=4, design_demand=4).run(
        prepared, outputs=Outputs(plan=True)
    )
    assert result.outputs.plan[0, 0].design_demand == 4
    if "pool" in prepared.rosters:
        pooled = CapacityQuery(
            SHARED,
            t3api.Mesh(
                "te-16", 16, t3api.CentralizedTE("optimized", prefer_headroom=True)
            ),
        ).run(prepared)
        assert {edge.owner for edge in pooled.ingress} == {0}


@pytest.mark.timeout(120)
def test_placement_options(prepared):
    for name, alpha, cases, native, selected, workers in product(
        prepared.rosters,
        (1, 2.5),
        CASE_BATCHES,
        OUTPUTS,
        FLAGS,
        (1, 2),
    ):
        requested = Outputs(
            edge_flows=native.edge_flows,
            by_source=native.by_source,
            residual=native.residual,
            edge_reservations=native.edge_reservations,
            min_cut=native.min_cut,
            saturated_boundary_edges=native.saturated_boundary_edges,
            forwarding=native.program,
            cost_distribution=selected,
            calls=selected,
        )
        result = PlacementQuery(name, scale=alpha).run(
            prepared,
            cases=cases,
            workers=workers,
            outputs=requested,
        )
        assert result.scale == alpha
        assert result.cases == cases
        assert result.workers == workers
        assert result.delivered.shape == (len(cases), len(result.rows))
        for field in (
            "edge_flows",
            "by_source",
            "residual",
            "edge_reservations",
            "min_cut",
            "saturated_boundary_edges",
            "forwarding",
            "cost_distribution",
            "calls",
        ):
            assert (getattr(result.outputs, field) is not None) == getattr(
                requested, field
            )
