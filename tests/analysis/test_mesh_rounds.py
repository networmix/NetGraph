"""All controllers of a priority lay their LSPs together, on what older plans leave."""

import random
from collections import defaultdict

import pytest

import ngraph as ng
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.analysis.mesh_round_oracle import Pair, place
from tests.prepared import prepare

SEEDS = 600


def _run(net, demands, **outputs):
    p = prepare(net, demands={"d": demands}, units=UnitsSettings(1))
    given = ng.Outputs(plan=True, forwarding=True, edge_flows=True, **outputs)
    return p, PlacementQuery("d").run(p, outputs=given, workers=1)


def _mesh(name, count, *, admission="controlled", up_to=False, headroom=0, **routing):
    return ng.Mesh(
        name,
        count,
        ng.CentralizedTE("equal", **routing),
        admission=admission,
        up_to=up_to,
        traffic_matrix="forecast" if headroom else "measured",
        headroom=headroom or 1,
    )


@pytest.mark.parametrize("admission", ["controlled", "none"])
def test_two_pairs_of_a_priority_share_a_line_and_its_detour(admission):
    net = Network(
        ("S1", "S2", "A", "B", "M", "T"),
        (0, 1, 2, 2, 4),
        (2, 2, 5, 4, 5),
        (100, 100, 10, 10, 10),
        (1, 1, 1, 5, 5),
    )
    mesh = _mesh("gold", 8, admission=admission)
    demands = tuple(
        Demand(name, 8, ng.Flow((head,), (5,)), mesh)
        for name, head in (("one", 0), ("two", 1))
    )
    _, result = _run(net, demands)
    assert result.delivered.tolist() == [[8, 8]]
    assert [
        [(pair.design_demand, pair.bandwidth, pair.tunnels_up) for pair in plan.pairs]
        for plan in result.outputs.plan[0]
    ] == [[(8, 8, 8)], [(8, 8, 8)]]


@pytest.mark.parametrize("admission", ["controlled", "none"])
def test_a_demand_with_a_choice_of_tails_is_planned_once(admission):
    # Laid for the whole demand to each tail, the LSPs of `any` would fill S-X, and `one`
    # and the priority after it would find no room.
    net = Network(("S", "X", "A", "B"), (0, 1, 1), (1, 2, 3), (20, 20, 20), (1, 1, 1))
    mesh = _mesh("gold", 1, admission=admission)
    later = _mesh("later", 1, admission=admission)
    demands = (
        Demand("any", 5, ng.Flow((0,), (2, 3)), mesh),
        Demand("one", 10, ng.Flow((0,), (3,)), mesh),
        Demand("zlast", 5, ng.Flow((0,), (3,)), later, priority=1),
    )
    _, result = _run(net, demands)
    assert result.delivered.tolist() == [[5, 10, 5]]
    assert sum(pair.bandwidth for pair in result.outputs.plan[0, 0].pairs) in (5, 15)
    assert result.outputs.plan[0, 2].total_planned_bandwidth == 5


@pytest.mark.parametrize("admission", ["controlled", "none"])
def test_a_tail_that_cannot_be_reached_takes_no_part_of_a_choice(admission):
    # A-X and B-T are apart, so all of `any` is for X. Nothing else serves `one`.
    net = Network(("A", "B", "X", "T"), (0, 1), (2, 3), (10, 8), (1, 1))
    demands = [
        Demand("any", 8, ng.Flow((0,), (2, 3)), _mesh("gold", 1, admission=admission)),
        Demand("one", 5, ng.Flow((0,), (3,)), _mesh("pin", 1, admission=admission)),
    ]
    _, result = _run(net, demands)
    assert result.delivered.tolist() == [[8, 0]]
    assert [
        {pair.destination: (pair.design_demand, pair.bandwidth) for pair in plan.pairs}
        for plan in result.outputs.plan[0]
    ] == [{2: (8, 8), 3: (0, 0)}, {3: (5, 0)}]
    # No tail can be reached: the demand is short of its rate once.
    apart = Network(("A", "B", "X", "T"), (1, 1), (2, 3), (10, 8), (1, 1))
    _, result = _run(apart, demands[:1])
    assert sum(p.design_demand for p in result.outputs.plan[0, 0].pairs) == 8


@pytest.mark.parametrize("admission", ["controlled", "none"])
def test_demands_share_the_lsps_of_a_forecast(admission):
    # Two LSPs laid for 8 take one link each. The units of the three demands, 2, 1 and 1,
    # go to them in turn, so the second unit of `a` and that of `c` take the longer way.
    net = Network(("S", "T"), (0, 0), (1, 1), (5, 5), (1, 2))
    mesh = _mesh("gold", 2, admission=admission, headroom=2)
    demands = tuple(
        Demand(name, rate, ng.Flow((0,), (1,)), mesh)
        for name, rate in (("a", 2), ("b", 1), ("c", 1))
    )
    _, result = _run(net, demands)
    assert result.delivered.tolist() == [[2, 1, 1]]
    assert result.outputs.edge_flows.links[0, :, :, 0].tolist() == [
        [1, 1],
        [1, 0],
        [0, 1],
    ]


def _random_question(rng):
    nodes = rng.randint(3, 5)
    net = [
        (*rng.sample(range(nodes), 2), rng.randint(0, 9), rng.randint(1, 3))
        for _ in range(rng.randint(nodes - 1, 7))
    ]
    names = tuple(f"n{i}" for i in range(nodes))
    network = Network(names, *map(tuple, zip(*net, strict=True)))
    meshes, demands = {}, []
    # Paths for a forecast count on what other traffic would carry at its own forecast,
    # which the reference does not work out.
    forecast = rng.random() < 0.5
    for priority in range(rng.randint(1, 3)):
        admission = rng.choice(["controlled", "none"])
        # The address m[2] comes before m[10].
        kinds = [
            _mesh(
                f"p{priority}/m[{number}]",
                rng.randint(1, 4),
                admission=admission,
                up_to=rng.random() < 0.4,
                prefer_headroom=rng.random() < 0.4,
                headroom=rng.choice([0, 1, 2]) if forecast else 0,
            )
            for number in (10, 2)
        ]
        meshes.update((mesh.name, mesh) for mesh in kinds)
        plain = ng.ForwardingModel(
            ng.ShortestPaths(), name=f"p{priority}", admission=admission
        )
        for _ in range(rng.randint(1, 4)):
            head, tail = rng.sample(range(nodes), 2)
            beside = not forecast and rng.random() < 0.3
            model = plain if beside else rng.choice(kinds)
            flow = ng.Flow((head,), (tail,))
            amount = rng.randint(0, 9)
            demands.append(
                Demand(f"d{len(demands)}", amount, flow, model, priority=priority)
            )
    return network, meshes, demands


def _pair(mesh, key, demand, closed):
    return Pair(
        *key[2:],
        demand,
        mesh.count,
        mesh.up_to,
        mesh.routing.prefer_headroom,
        closed,
    )


def test_random_priorities_equal_the_reference():
    laid = short = 0
    for seed in range(SEEDS):
        network, meshes, demands = _random_question(random.Random(seed))
        p, result = _run(network, tuple(demands))
        graph, refs = p._topology.graph, p._topology.edge_refs
        edges = list(
            zip(
                graph.edge_sources().tolist(),
                graph.edge_destinations().tolist(),
                graph.edge_capacity_units().tolist(),
                graph.edge_costs().tolist(),
                strict=True,
            )
        )
        ids = {ref: e for e, ref in enumerate(refs)}
        # A direction written with no capacity carries no path at all.
        closed = frozenset(e for e, edge in enumerate(edges) if edge[2] == 0)
        rows = {row.demand: i for i, row in enumerate(result.rows)}
        programs = result.outputs.forwarding[0].programs
        flows = result.outputs.edge_flows.links[0]
        left = [capacity for _, _, capacity, _ in edges]

        for priority in sorted({demand.priority for demand in demands}):
            asked, users, beside = defaultdict(int), defaultdict(list), [0] * len(edges)
            for demand in demands:
                if demand.priority != priority:
                    continue
                i = rows[demand.id]
                if not isinstance(demand.forwarding, ng.Mesh):
                    for ref, e in ids.items():
                        side = 0 if ref.from_ == network.link_source[ref.link] else 1
                        beside[e] += int(flows[i, ref.link, side])
                    continue
                (head,), (tail,) = demand.flows.sources, demand.flows.destinations
                name = demand.forwarding.name
                key = int(name[5:-1]), name, head, tail
                asked[key] += int(demand.rate) * int(demand.forwarding.headroom)
                users[key].append(i)
            # LSPs for a forecast come first, and the others get what they leave.
            turns = {"forecast": [], "measured": []}
            for key in sorted(asked):
                turns[meshes[key[1]].traffic_matrix].append(key)
            for keys in turns.values():
                pairs = [_pair(meshes[key[1]], key, asked[key], closed) for key in keys]
                layout = place(edges, left, pairs)
                left = layout.left
                for k, key in enumerate(keys):
                    lsps = layout.lsps[k]
                    laid += (up := sum(lsp.path is not None for lsp in lsps))
                    short += layout.planned(k) < asked[key]
                    for i in users[key]:
                        (plan,) = result.outputs.plan[0, i].pairs
                        assert (
                            plan.design_demand,
                            plan.bandwidth,
                            plan.tunnels_up,
                        ) == (
                            asked[key],
                            layout.planned(k),
                            up,
                        ), seed
                        paths = [
                            tuple(ids[hop] for hop in tunnel.hops)
                            if tunnel.hops
                            else None
                            for tunnel in programs[i].tunnels
                        ]
                        if not paths:  # No path leads to the tail at all.
                            assert not up, seed
                            continue
                        assert plan.tunnel_count == layout.counts[k], seed
                        assert paths == [lsp.path for lsp in lsps], (seed, key)
            left = [max(0, a - b) for a, b in zip(left, beside, strict=True)]
    assert laid > 1500 and short > 200
