"""Cost reports use delivered traffic and preserve marginal/path meanings."""

import netgraph_core as ngc
from netlab_model import DeliveredByPathCost, MarginalCurve

import ngraph as t3api
from ngraph import Flow
from ngraph.analysis.costs import cost_distribution
from ngraph.analysis.placement import policy_roster, remove_policies, replace_matrix
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.prepared import native_topology, prepare, prepare_network


def test_shortest_sources_have_distinct_exact_cost_bins():
    network = Network(("a", "b", "t"), (0, 1), (2, 2), (3, 4), (2, 5))
    topology = native_topology(network, 1)
    config = ngc.FlowPolicyConfig(routing=ngc.ShortestPaths())
    destinations = [topology.node_id_by_name["t"]]
    result = ngc.evaluate_demand(
        topology.graph,
        [topology.node_id_by_name["a"], topology.node_id_by_name["b"]],
        destinations,
        ngc.EvaluationOptions(
            config, offer=8, outputs=ngc.OutputOptions(by_source=True)
        ),
    )
    report, unavailable = cost_distribution(
        topology, config, result, destinations, topology.disabled
    )
    # RR8 gives4/4: equal-source lossless prefix stops at6, giving3/3.
    assert isinstance(report, DeliveredByPathCost)
    assert [
        (row.cost, row.physical_path_cost, row.delivered_units) for row in report.bins
    ] == [(2, 2, 3), (5, 5, 3)]
    assert report.cost_domain == "physical_network" and not unavailable
    lossy = ngc.FlowPolicyConfig(
        routing=ngc.ShortestPaths(), admission=ngc.Admission.LOSSY
    )
    result = ngc.evaluate_demand(
        topology.graph,
        [0, 1],
        destinations,
        ngc.EvaluationOptions(
            lossy, offer=8, outputs=ngc.OutputOptions(by_source=True)
        ),
    )
    report, unavailable = cost_distribution(
        topology, lossy, result, destinations, topology.disabled
    )
    assert [(row.cost, row.delivered_units) for row in report.bins] == [(2, 3), (5, 4)]
    assert not unavailable


def test_controller_curve_is_not_a_path_histogram():
    network = Network(("a", "b", "t"), (0, 1, 0), (1, 2, 2), (2, 2, 3), (1, 2, 5))
    prepared = prepare_network(network)
    topology = prepared._topology
    prepared = prepare(
        prepared.network,
        units=UnitsSettings(prepared.q),
        demands={
            "load": (
                Demand(
                    "controller",
                    5,
                    Flow((0,), (2,)),
                    forwarding=t3api.ForwardingModel(t3api.CentralizedTE("optimized")),
                ),
            )
        },
    )
    demands = prepared.rosters["load"]
    ledger, policies = policy_roster(topology, demands._demands, topology.disabled)
    try:
        (result,) = replace_matrix(ledger, policies, [5])
        report, unavailable = cost_distribution(
            topology, demands._demands[0].config, result, [2], topology.disabled
        )
        assert isinstance(report, MarginalCurve)
        assert [(row.marginal_cost, row.units) for row in report.bins] == [
            (3, 2),
            (5, 3),
        ]
        assert (
            sum(row.marginal_cost * row.units for row in report.bins)
            == result.total_cost
            == 21
        )
        assert not unavailable
    finally:
        remove_policies(policies)
