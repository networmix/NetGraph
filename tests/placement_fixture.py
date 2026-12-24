"""Typed inputs for direct placement checks."""

from dataclasses import dataclass
from fractions import Fraction
from types import SimpleNamespace

import netgraph_core as ngc
import numpy as np

from ngraph import Case, Flow, ForwardingModel, Outputs, ShortestPaths, Unavailable
from ngraph.analysis.placement import PlacementQuery, remove_policies
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from ngraph.results import Endpoints
from tests.forwarding_inputs import declared
from tests.prepared import direction_name, link_columns, prepare


def network_of(edges, *, nodes=()):
    rows = sorted(edges, key=lambda row: row[:2])
    names = sorted(set(nodes) | {name for row in rows for name in row[:2]})
    indices = {name: i for i, name in enumerate(names)}
    return Network(
        names,
        *link_columns(
            [
                (indices[source], indices[target], amount, cost)
                for source, target, amount, cost in rows
            ]
        ),
    )


@dataclass(frozen=True)
class Traffic:
    source: str | tuple[str, ...]
    target: str | tuple[str, ...]
    amount: object
    forwarding: object
    id: str
    priority: int


_ECMP = ForwardingModel(ShortestPaths())


def demand(
    source,
    target,
    volume,
    policy=_ECMP,
    *,
    id="",
    priority=0,
):
    return Traffic(source, target, volume, policy, id, priority)


def matrix(
    network,
    specs,
    *,
    q=1,
    excluded_nodes=(),
    excluded_links=(),
    details=False,
    by_source=False,
    program=False,
):
    indices = {name: i for i, name in enumerate(network.node_names)}
    members = lambda value: (value,) if isinstance(value, str) else value  # noqa: E731
    demands = tuple(
        item
        if isinstance(item, Demand)
        else Demand(
            item.id or f"load|{i}",
            item.amount,
            Flow(
                tuple(indices[name] for name in members(item.source)),
                tuple(indices[name] for name in members(item.target)),
            ),
            priority=item.priority,
            forwarding=declared(item.forwarding),
        )
        for i, item in enumerate(specs)
    )
    from tests.controller.helpers import labels

    prepared = prepare(network, demands={"load": demands}, units=UnitsSettings(q))
    result = PlacementQuery("load").run(
        prepared,
        cases=(
            Case(
                nodes=tuple(indices[name] for name in excluded_nodes),
                links=tuple(
                    labels(network).index(link) if isinstance(link, str) else link
                    for link in excluded_links
                ),
            ),
        ),
        workers=1,
        outputs=Outputs(
            edge_flows=details,
            by_source=by_source,
            forwarding=program,
            cost_distribution=details,
            cost=True,
            plan=True,
            by_tunnel=details,
            drops_by_edge=True,
        ),
    )
    return prepared, placement_readings(prepared, "load", result)


def placement_readings(prepared, roster, result, case=0):
    """Read public case arrays using the identities from a fixture's preparation."""
    bound = prepared.rosters[roster]
    topology = bound._topology
    names = prepared.network.node_names
    outputs = result.outputs

    def optional(name, at):
        array = getattr(outputs, name)
        return None if array is None else array[at]

    def native_edges(values, at):
        if values is None:
            return None
        edge_load = np.zeros(len(topology.edge_refs), dtype=np.int64)
        edge_load[topology.link_edges] = values.links[at]
        if values.ingress is not None:
            for ref, amount in zip(result.ingress, values.ingress[at], strict=True):
                edge_load[topology._edge_id_by_ref[ref]] = amount
        return edge_load

    rows = []
    for i, (row, demand) in enumerate(zip(result.rows, bound._demands, strict=True)):
        at = case, i
        cost = optional("cost", at)
        distribution = optional("cost_distribution", at)
        drops = [
            (topology._edge_id_by_ref[item.edge], item.units)
            for item in outputs.drops_by_edge[at]
        ]
        requested = int(result.requested[at])
        admitted = int(result.admitted[at])
        delivered = int(result.delivered[at])
        case_values = SimpleNamespace(
            requested=requested,
            admitted=admitted,
            delivered=delivered,
            offered=requested if result.admission[i] == "none" else None,
            unadmitted=requested - admitted,
            source_drops=int(result.source_drops[at]),
            edge_drops=drops,
            total_cost=None if isinstance(cost, Unavailable) else cost,
            by_source=optional("by_source", at),
            by_tunnel=optional("by_tunnel", at),
            plan=optional("plan", at),
            termination=ngc.Termination(int(result.termination[at])),
            program=None
            if outputs.forwarding is None
            else outputs.forwarding[case].programs[i],
            edge_flows=native_edges(outputs.edge_flows, at),
            edge_reservations=native_edges(outputs.edge_reservations, at),
            residual=native_edges(outputs.residual, at),
            min_cut=(
                None
                if (cut := optional("min_cut", at)) is None
                or isinstance(cut, Unavailable)
                else [topology._edge_id_by_ref[edge] for edge in cut]
            ),
        )
        rows.append(
            SimpleNamespace(
                id=demand.id,
                base_id=row.demand,
                endpoints=Endpoints(
                    tuple(names[j] for j in row.flow.sources),
                    tuple(names[j] for j in row.flow.destinations),
                ),
                reference_request_units=int(result.reference[i]),
                pool=demand.pool,
                result=case_values,
                cost_distribution=None
                if isinstance(distribution, Unavailable)
                else distribution,
            )
        )
    reference = sum(int(value) for value in result.reference)
    delivered = sum(int(value) for value in result.delivered[case])
    return SimpleNamespace(
        rows=tuple(rows),
        totals=SimpleNamespace(
            reference_request_units=reference,
            delivered_units=delivered,
            reference_shortfall_units=reference - delivered,
            feasible=reference == delivered,
            unadmitted_units=reference
            - sum(int(value) for value in result.admitted[case]),
            source_drop_units=sum(int(value) for value in result.source_drops[case]),
            edge_drop_units=sum(int(value) for value in result.edge_drops[case]),
            delivery_ratio=Fraction(delivered, reference) if reference else Fraction(1),
        ),
        dead_caps=None
        if isinstance(result.dead_caps[case], Unavailable)
        else result.dead_caps[case],
        failure=result.failures.get(case),
    )


def named_flows(prepared, row):
    network = prepared.network
    names = network.node_names
    labels = []
    occurrences = {}
    for a, b in zip(network.link_source, network.link_target, strict=True):
        pair = (names[a], names[b])
        ordinal = occurrences.get(pair, 0)
        occurrences[pair] = ordinal + 1
        labels.append(f"{pair[0]}|{pair[1]}|{ordinal}")
    return {
        (labels[ref.link], direction_name(network, ref)): int(value)
        for ref, value in zip(
            prepared._topology.edge_refs, row.result.edge_flows, strict=True
        )
        if value
    }


def replace_matrix(ledger, policies, requests, outputs=None):
    """Remove the whole previous matrix, then submit all requests as one batch."""
    remove_policies(policies)
    actions = [
        ngc.Replace(policy, request)
        for policy, request in zip(policies, requests, strict=True)
    ]
    return tuple(
        ngc.apply_actions(ledger, actions, mode=ngc.BatchMode.ORDERED, outputs=outputs)
    )
