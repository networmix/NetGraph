"""Weight tables of the indexed interface."""

import pickle

import pytest

from ngraph import (
    Case,
    Flow,
    ForwardingModel,
    InputError,
    Outputs,
    PinnedDAG,
    PinnedRoutes,
    RouteSpec,
    ShortestPaths,
)
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import DirectedLink, Network
from ngraph.model.demand import Demand
from tests.prepared import prepare

S, A, B, T = range(4)
SA, SB, AT, BT = range(4)
# sb costs one more, so only a failure of the other branch makes it a next hop.
NETWORK = Network(
    ("S", "A", "B", "T"), (S, S, A, B), (A, B, T, T), (10,) * 4, (1, 2, 1, 1)
)
WEIGHTED = ShortestPaths(allocation="weighted", edge_weights="w")


def model(entries, routing=WEIGHTED, **fields):
    weights = {"w": tuple((DirectedLink(*ref), value) for ref, value in entries)}
    return ForwardingModel(routing, admission="none", weights=weights, **fields)


def queries(forwarding):
    flow = Flow((S,), (T,))
    demands = {"d": (Demand("d", 8, flow, forwarding=forwarding),)}
    prepared = prepare(NETWORK, demands=demands, units=UnitsSettings(1))
    placement = PlacementQuery("d")
    capacity = CapacityQuery((flow,), forwarding, offer=8)
    return prepared, (placement, capacity)


@pytest.mark.parametrize("which", [0, 1])
@pytest.mark.parametrize("workers", [1, 3])
def test_the_first_case_in_caller_order_is_refused(which, workers):
    prepared, found = queries(model([((SA, S), 3)]))
    query = found[which]
    assert query.run(prepared).delivered.tolist() == [[8]]
    # The metric change puts case 1 on a graph of its own, before case 2.
    cases = (Case(links=(BT,)), Case(metrics={SA: 5}), Case(links=(AT,)), Case())
    with pytest.raises(InputError) as error:
        query.run(prepared, cases=cases, workers=workers)
    root = ("demands", "d", 0) if which == 0 else ("query",)
    assert error.value.path == (*root, "forwarding", "weights", "w")
    assert error.value.value == DirectedLink(SB, S)
    assert "case 1: router 'S' has weights but none for its next hop '1'" in str(
        error.value
    )
    copy = pickle.loads(pickle.dumps(error.value))
    assert (str(copy), copy.path) == (str(error.value), error.value.path)
    # The other order of the same cases names the other failure.
    with pytest.raises(InputError, match="case 0"):
        query.run(prepared, cases=cases[2:], workers=workers)


@pytest.mark.parametrize("which", [0, 1])
def test_routers_without_entries_split_equally(which):
    prepared, found = queries(model([((SA, S), 3), ((SB, S), 0)]))
    result = found[which].run(prepared, cases=(Case(), Case(links=(SA,))))
    assert result.delivered.tolist() == [[8], [0]]
    prepared, found = queries(model([((AT, A), 5)]))
    result = found[which].run(prepared, cases=(Case(), Case(links=(SA,))))
    assert result.delivered.tolist() == [[8], [8]]


EDGES = ((SA, S), (SB, S), (AT, A), (BT, B))
PINNED = [
    (
        PinnedRoutes(("r",), allocation="weighted", edge_weights="w"),
        {"routes": {"r": RouteSpec(head=S, support="s")}},
    ),
    (PinnedDAG("s", allocation="weighted", edge_weights="w"), {}),
]


@pytest.mark.parametrize(("routing", "fields"), PINNED)
def test_a_written_support_shows_its_next_hops_without_a_case(routing, fields):
    def pinned(entries, edges=EDGES):
        supports = {"s": tuple(DirectedLink(*edge) for edge in edges)}
        return model(entries, routing, supports=supports, **fields)

    with pytest.raises(InputError) as error:
        queries(pinned([((SA, S), 3)]))
    assert error.value.path[-3:] == ("forwarding", "weights", "w")
    assert "case" not in str(error.value)
    # A branch that ends before the destination is no next hop.
    prepared, (placement, _) = queries(pinned([((SA, S), 3)], EDGES[:3]))
    assert placement.run(prepared).delivered.tolist() == [[8]]
    prepared, (placement, _) = queries(pinned([((SA, S), 3), ((SB, S), 1)]))
    result = placement.run(prepared, outputs=Outputs(edge_flows=True))
    assert result.outputs.edge_flows.links[0, 0, :, 0].tolist() == [6, 2, 6, 2]


def test_a_capacity_of_zero_moves_a_next_hop_and_a_smaller_one_does_not():
    prepared, (query, _) = queries(model([((SA, S), 3)]))
    cases = (Case(capacities={SA: 8}), Case(capacities={SA: 0}))
    with pytest.raises(InputError, match="case 1:"):
        query.run(prepared, cases=cases)


def test_a_failure_rechecks_every_demand_it_moves():
    forwarding = model([((SA, S), 3), ((AT, A), 1)])
    demands = tuple(
        Demand(name, 1, Flow((source,), (target,)), forwarding=forwarding)
        for name, source, target in (("near", S, A), ("back", A, B), ("far", S, T))
    )
    prepared = prepare(NETWORK, demands={"d": demands}, units=UnitsSettings(1))
    query = PlacementQuery("d")
    # A reaches B through T for 2, against 3 through S.
    assert query.run(prepared).delivered.tolist() == [[1, 1, 1]]
    for cases, case, demand, hop in (
        # With bt down only "back" moves, to A's link back to S.
        ((Case(), Case(links=(BT,))), 1, 1, DirectedLink(SA, A)),
        # With at down "back" and "far" both move, and the first is named.
        ((Case(), Case(links=(AT,)), Case(links=(BT,))), 1, 1, DirectedLink(SA, A)),
        # With A down only "far" is left to move.
        ((Case(), Case(nodes=(A,))), 1, 2, DirectedLink(SB, S)),
    ):
        with pytest.raises(InputError, match=f"case {case}:") as error:
            query.run(prepared, cases=cases)
        assert error.value.path[:3] == ("demands", "d", demand)
        assert error.value.value == hop
