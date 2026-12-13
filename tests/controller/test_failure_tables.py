"""WCMP controller tables in failure cases: per-case tables, fixed group caps, dead groups.

A failure case's converged table is built on the failed topology. Repair prunes
the nominal program, without computing a new group table. A root group with no live member keeps
its cap: its members stay in the program at their nominal shares and are black
holes, so its share is dropped at its router. Expected values are derived by hand
in each test; LOSSY figures forward the case table's own program natively.
"""

from __future__ import annotations

import heapq
import math
import random
import re
from collections import defaultdict
from dataclasses import replace
from fractions import Fraction

import netgraph_core as ngc
import pytest

from ngraph import Case, DeadCap, Elements, Outputs
from ngraph.analysis.placement import PlacementQuery
from ngraph.model._typed_network import Network
from tests.controller.helpers import (
    demand,
    labels,
    physical_case,
    prepared,
    table,
    tree,
)
from tests.controller.test_tables import fixture
from tests.placement_fixture import placement_readings

TABLE_READINGS = ("computed", "installed")
R30_LINKS = [("S", f"A{i}", 100, 1) for i in (1, 2, 3, 4)] + [
    (f"A{i}", "T", 100, 2) for i in (1, 2, 3, 4)
]
R30_TREE = {
    "s": tree(
        "S", (1, [(1, "S|A1|0"), (1, "S|A2|0")]), (1, [(1, "S|A3|0"), (1, "S|A4|0")])
    )
}


def test_group_removed_by_preference_does_not_keep_a_failure_share():
    links = [("S", "A1", 10), ("S", "A2", 10), ("A1", "T", 10), ("A2", "T", 10)]
    trees = {"s": tree("S", (1, [(1, "S|A1|0")]), (1, [(1, "S|A2|0")]))}
    prep = r30(links, trees, volume=8)
    last = physical_case(prep, links=("A1|T|0",)).links
    result = PlacementQuery("d").run(
        prep,
        cases=(Case(), Case(last_resort=Elements(links=last))),
        outputs=Outputs(loads=True),
        workers=1,
    )
    assert result.delivered.tolist() == [[8], [8]]
    for name, load, marked in zip(
        labels(prep.network),
        result.outputs.loads[0],
        result.outputs.loads[1],
        strict=True,
    ):
        assert sum(load) == 4, name
        assert sum(marked) == (8 if "A2" in name else 0), name


def r30(links=R30_LINKS, trees=R30_TREE, volume=300):
    return prepared(
        links,
        "^A[1-5]$",
        "^(S|T)$",
        [demand("^S$", "^T$", volume, id="r30")],
        scope="group",
        trees=trees,
    )


def request(scope, path):
    return scope, path


def explicit_cases(prep, rule):
    scope, path = rule
    if scope == "node":
        failure = physical_case(
            prep,
            nodes=tuple(
                name for name in prep._topology.node_names if re.match(path, name)
            ),
        )
    else:
        failure = physical_case(
            prep,
            links=tuple(
                name
                for name in labels(prep.network)
                if re.match(path, name.rsplit("|", 1)[0])
            ),
        )
    return Case(), failure


def _reaction_facts(prep, repair=False):
    net = prep.network
    with_facts = Network(
        net.node_names,
        net.link_source,
        net.link_target,
        tuple(map(tuple, net.link_capacity)),
        tuple(map(tuple, net.link_metric)),
        node_local_repair=(repair,) * len(net.node_names),
    )
    return replace(prep, network=with_facts)


def case_readings(prep, failures, readings=TABLE_READINGS, *, repair=False):
    prep = _reaction_facts(prep, repair)
    query = PlacementQuery("d")
    _, case = explicit_cases(prep, failures)
    opts = Outputs(drops_by_edge=True)
    visible = {}
    if "computed" in readings:
        value = query.run(prep, cases=(case,), outputs=opts, workers=1)
        visible["computed"] = placement_readings(prep, "d", value)
    if "installed" in readings:
        value = query.run(prep, outputs=Outputs(forwarding=True), workers=1)
        installed = value.outputs.forwarding[0]._run(
            cases=(case,), outputs=opts, workers=1
        )
        visible["installed"] = placement_readings(prep, "d", installed)
    return visible


def dead(prep, destination, router, group, share):
    ids = prep._topology.node_id_by_name
    return DeadCap(ids[destination], ids[router], group, share)


def delivered(state):
    return [row.result.delivered for row in state.rows]


def case_mask(prep, nodes=(), links=()):
    case = physical_case(prep, nodes=nodes, links=links)
    topology = prep._topology
    mask = topology.graph.eligibility(
        excluded_nodes=case.nodes,
        excluded_edges=topology.link_edges[list(case.links)].ravel(),
    )
    return ngc.Eligibility.intersect(topology.disabled, mask)


def tables(prep, mask):
    return prep.rosters["d"]._setup.case_tables(
        prep._topology,
        prep.rosters["d"],
        mask,
        context="case c state s",
    )


def row(prep, table, router):
    graph, topology = prep._topology.graph, prep._topology
    node = topology.node_id_by_name[router]
    sources = graph.edge_sources()
    return {
        labels(prep.network)[topology.edge_refs[e].link]: table.weights[e]
        for e in (int(x) for x in table.dag.via_edges())
        if int(sources[e]) == node
    }


def lossy(prep, table, source, target, units, mask):
    """The case table's program for one demand, forwarded LOSSY natively."""
    topology = prep._topology
    endpoints = type(prep.rosters["d"]._demands[0].endpoints)((source,), (target,))
    config = prep.rosters["d"]._setup.leaf_config(topology, table, endpoints, mask)
    config = ngc.FlowPolicyConfig(routing=config.routing, admission=ngc.Admission.LOSSY)
    result = ngc.evaluate_demand(
        topology.graph,
        [topology.node_id_by_name[source]],
        [topology.node_id_by_name[target]],
        ngc.EvaluationOptions(config, offer=units),
    )
    drops = {
        labels(prep.network)[topology.edge_refs[int(e)].link]: u
        for e, u in result.edge_drops
        if u
    }
    return result.delivered, drops


# --- groups: partial and dead ------------------------------------------------------------------------------------


def test_a_partly_failed_group_reflattens_within_its_cap():
    # S-A1 fails: group 0 keeps its half on A2; A3 and A4 keep a quarter each (2:1:1).
    # LOSSLESS: A2 carries x/2 <= 100, so 200 (201 puts 101 on A2). Stale: 75 x 4,
    # A1's 75 dropped. A recomputed 1:2 group split would admit 300.
    prep = r30()
    states = case_readings(prep, request("link", "^S\\|A1$"))
    assert [delivered(states[s]) for s in TABLE_READINGS] == [[200], [225]]
    assert states["computed"].dead_caps == ()
    assert states["installed"].dead_caps is None
    table = tables(prep, case_mask(prep, links=["S|A1|0"]))["T"]
    assert row(prep, table, "S") == {"S|A2|0": 2, "S|A3|0": 1, "S|A4|0": 1}
    mask = case_mask(prep, links=["S|A1|0"])
    assert lossy(prep, table, "S", "T", 300, mask)[0] == 250


def test_a_dead_group_keeps_its_cap_and_drops_it_at_its_router():
    # Group 0 dead: its members stay at 1:1:1:1 and are black holes. LOSSLESS stops at
    # the first unit RR gives a dead member: A1 first gives 0; A3, A4 dead gives 2.
    prep = r30()
    first = case_readings(prep, request("link", "^S\\|A[12]$"))
    assert [delivered(first[s]) for s in TABLE_READINGS] == [[0], [150]]
    cap = dead(prep, "T", "S", 0, Fraction(1, 2))
    assert first["computed"].dead_caps == (cap,)
    last = case_readings(prep, request("link", "^S\\|A[34]$"))
    assert [delivered(last[s]) for s in TABLE_READINGS] == [[2], [150]]
    assert last["computed"].dead_caps == (dead(prep, "T", "S", 1, Fraction(1, 2)),)
    mask = case_mask(prep, links=["S|A1|0", "S|A2|0"])
    table = tables(prep, mask)["T"]
    assert row(prep, table, "S") == dict.fromkeys(
        ("S|A1|0", "S|A2|0", "S|A3|0", "S|A4|0"), 1
    )
    # LOSSY: 75 per member, the dead half dropped on S's own links (not 200 by spill).
    assert lossy(prep, table, "S", "T", 300, mask) == (
        150,
        {"S|A1|0": 75, "S|A2|0": 75},
    )


DOM4_LINKS = [
    ("S", "A", 100),
    ("S", "B", 100),
    ("U", "B", 100),
    ("A", "t", 100),
    ("B", "Y1", 100),
    ("B", "Y2", 100),
    ("Y1", "t", 100),
    ("Y2", "t", 100),
]
DOM4_TREES = {
    "s": tree("S", (1, [(1, "S|A|0")]), (1, [(1, "S|B|0")])),
    "u": tree("U", (1, [(1, "U|B|0")])),
}


def dom4(scope="group"):
    return prepared(
        DOM4_LINKS,
        "^(A|B|Y1|Y2)$",
        "^(S|U|t)$",
        [demand("^S$", "^t$", 100, id="s"), demand("^U$", "^t$", 100, id="u")],
        scope=scope,
        trees=DOM4_TREES,
    )


def test_live_routers_keep_their_failed_topology_rows():
    # S-B and B-Y1 fail. S's group {S->B} is dead; B still carries U's traffic on its
    # new row B->Y2. Keeping B's nominal row (B->Y1, B->Y2) would send half of U's
    # traffic into the failed B->Y1 (U 50).
    prep = dom4()
    states = case_readings(prep, request("link", "^(S\\|B|B\\|Y1)$"))
    assert delivered(states["computed"]) == [1, 100]
    mask = case_mask(prep, links=["S|B|0", "B|Y1|0"])
    table = tables(prep, mask)["t"]
    assert row(prep, table, "B") == {"B|Y2|0": 1}
    assert lossy(prep, table, "S", "t", 100, mask) == (50, {"S|B|0": 50})
    assert lossy(prep, table, "U", "t", 100, mask) == (100, {})


def h_split(weights, total):
    """Highest averages unit by unit, ties to the earlier member: (held, unit owners)."""
    held, owners = [0] * len(weights), []
    for _ in range(total):
        best = max(
            (i for i, w in enumerate(weights) if w > 0),
            key=lambda i: (Fraction(weights[i], held[i] + 1), -i),
        )
        held[best] += 1
        owners.append(best)
    return held, owners


def nominal_next_hops(domain, pairs, costs):
    """Each domain node's tight next hops toward its nearest exit (exit links cost 0)."""
    exits = [d for d in domain if (d, "t") in pairs]
    near = defaultdict(list)
    for a, b in pairs:
        if a in domain and b in domain:
            near[a].append(b)
            near[b].append(a)
    dist, heap = dict.fromkeys(exits, 0), [(0, e) for e in exits]
    while heap:
        d, n = heapq.heappop(heap)
        for m in near[n]:
            if d + costs[frozenset((n, m))] < dist.get(m, math.inf):
                dist[m] = d + costs[frozenset((n, m))]
                heapq.heappush(heap, (dist[m], m))
    hops = {n: ["t"] if n in exits else [] for n in domain}
    for n in domain:
        if n not in exits and n in dist:
            hops[n] = [
                m for m in near[n] if dist[n] == costs[frozenset((n, m))] + dist[m]
            ]
    return hops, dist


def domain_oracle(domain, pairs, costs, ups, shapes, nodes, links):
    """Per source: converged and repair (LOSSY delivered, LOSSLESS admitted), stale delivered."""
    hops, dist = nominal_next_hops(domain, pairs, costs)

    def up(a, b):
        return not ({(a, b), (b, a)} & links or {a, b} & nodes)

    def reach(starts, step):
        seen, pending = set(starts), list(starts)
        while pending:
            for m in step(pending.pop()):
                if m not in seen:
                    seen.add(m)
                    pending.append(m)
        return seen

    near = defaultdict(list)
    for a, b in pairs:
        if a in domain and b in domain and up(a, b):
            near[a].append(b)
            near[b].append(a)
    exits = [d for d in domain if (d, "t") in pairs and up(d, "t")]
    reached = {
        "converged": reach(exits, near.__getitem__),
        "repair": reach(
            ["t"], lambda n: [m for m in domain if n in hops[m] and up(m, n)]
        ),
    }
    want = {}
    for s, ds in ups.items():
        together, shares = shapes[s]
        members = sorted(ds)
        nominal = dict(zip(ds, shares, strict=True))
        for state, alive in reached.items():
            live = {d: up(s, d) and d in alive for d in ds}
            if state == "repair":
                # A surviving nominal route carries the whole offer here; no link binds.
                want[s, state] = (120, 120) if any(live.values()) else (0, 0)
                continue
            weights = {d: Fraction(nominal[d], sum(shares)) for d in ds}
            if together and any(live.values()):
                total = sum(nominal[d] for d in ds if live[d])
                weights = {d: Fraction(nominal[d] * live[d], total) for d in ds}
            scale = math.lcm(*(w.denominator for w in weights.values()))
            held, owners = h_split([int(weights[d] * scale) for d in members], 120)
            lossy = sum(h for h, d in zip(held, members, strict=True) if live[d])
            dead = (k for k, i in enumerate(owners) if not live[members[i]])
            # No live member: no row, or one that delivers nothing.
            want[s, state] = (lossy, next(dead, 120)) if any(live.values()) else (0, 0)
        held, _ = h_split([nominal[d] for d in members], 120)
        arrive = defaultdict(int)
        for h, d in zip(held, members, strict=True):
            arrive[d] += h if up(s, d) else 0
        delivered = 0
        for n in sorted(domain, key=lambda n: -dist.get(n, -1)):
            units = arrive.pop(n, 0)
            outs = sorted(hops[n])
            for j, m in enumerate(outs if units and n not in nodes else ()):
                share = units // len(outs) + (j < units % len(outs))
                if up(n, m) and m == "t":
                    delivered += share
                elif up(n, m):
                    arrive[m] += share
        want[s, "stale"] = delivered
    return want


def test_random_domains_match_an_independent_forwarding_oracle():
    # BGP-edge sources S and U, each with two random uplinks into a random domain
    # (one root group per uplink, or one group over both), t behind two exits; one
    # or two failed links, or a failed domain node; offers 120 (capacity never binds).
    # The oracle derives every state from the stated rules alone. Converged: an
    # uplink is live when it survives and its tail reaches a surviving exit inside the
    # domain; repair: when its tail still reaches t over surviving nominal next hops.
    # A group with a live child keeps its cap on its live children, a dead group its
    # nominal children at their shares, black-holed. Simultaneous (LOSSY) delivers the
    # live members' highest-averages shares; ordered (LOSSLESS) admits the units
    # before the first one into a dead member. Stale forwards the nominal programs
    # with the failures as black holes, round-robin at the domain's routers.
    rng = random.Random(20261031)
    checked = 0
    for _ in range(60):
        domain = [f"D{i}" for i in range(6)]
        pairs = {
            (a, b)
            for i, a in enumerate(domain)
            for b in domain[i + 1 :]
            if rng.random() < 0.45
        }
        pairs |= {("D4", "t"), ("D5", "t")}
        ups = {s: sorted(rng.sample(domain[:4], 2)) for s in ("S", "U")}
        pairs |= {(s, d) for s, ds in ups.items() for d in ds}
        costs = {frozenset(p): rng.randint(1, 3) for p in pairs}
        shapes, trees = {}, {}
        for s, ds in ups.items():
            together = rng.random() < 0.5
            shares = [1 if together else rng.choice((1, 2)), rng.choice((1, 2))]
            shapes[s] = (together, shares)
            leaves = [(w, f"{s}|{d}|0") for w, d in zip(shares, ds, strict=True)]
            groups = [(1, leaves)] if together else [(w, [(1, n)]) for w, n in leaves]
            trees[s.lower()] = tree(s, *groups)
        try:
            prep = prepared(
                [(a, b, 1000, costs[frozenset((a, b))]) for a, b in sorted(pairs)],
                "^D[0-5]$",
                "^(S|U|t)$",
                [demand("^S$", "^t$", 120, id="s"), demand("^U$", "^t$", 120, id="u")],
                scope="group",
                trees=trees,
            )
        except ValueError:
            continue  # a nominal declaration part B refuses (no route to t)
        if rng.random() < 0.3:
            nodes, links = {rng.choice(domain)}, set()
            failures = request("node", f"^{next(iter(nodes))}$")
        else:
            inner = sorted(pairs - {("D4", "t"), ("D5", "t")})
            nodes, links = set(), set(rng.sample(inner, rng.randint(1, 2)))
            path = "|".join(f"{a}\\|{b}" for a, b in links)
            failures = request("link", f"^({path})$")
        want = domain_oracle(domain, pairs, costs, ups, shapes, nodes, links)
        result = case_readings(prep, failures)
        for source in ("S", "U"):
            computed = [
                r.result.admitted
                for r in result["computed"].rows
                if r.id[0] == source.lower()
            ]
            installed = [
                r.result.delivered
                for r in result["installed"].rows
                if r.id[0] == source.lower()
            ]
            assert sum(computed) == want[source, "converged"][1]
            assert installed == [want[source, "stale"]]
            checked += 1
    assert checked >= 50


def test_a_router_with_no_route_leaves_its_demands_roster():
    # One demand from S and U; S's only uplink fails: S leaves the equal source roster
    # and U carries all 100 (keeping S's share would admit 0: RR's first unit is S's).
    prep = prepared(
        [("S", "A", 100), ("U", "B", 100), ("A", "t", 100), ("B", "t", 100)],
        "^(A|B)$",
        "^(S|U|t)$",
        [demand("^(S|U)$", "^t$", 100, id="su")],
        scope="group",
        trees={
            "s": tree("S", (1, [(1, "S|A|0")])),
            "u": tree("U", (1, [(1, "U|B|0")])),
        },
    )
    assert delivered(case_readings(prep, request("link", "^S\\|A$"))["computed"]) == [
        100
    ]


# --- the disagreement check --------------------------------------------------------------------------------------

Z0_LINKS = [
    ("S", "A", 100),
    ("A", "t", 100),
    ("S", "B", 100),
    ("B", "X", 100),
    ("X", "t", 100),
    ("B", "Y", 100, 2),
    ("Y", "t", 0),
]


def z0(shares=(2, 1), extra=()):
    trees = {"s": tree("S", (shares[0], [(1, "S|A|0")]), (shares[1], [(1, "S|B|0")]))}
    return prepared(
        Z0_LINKS + list(extra),
        "^(A|B|X|Y|Z)$",
        "^(S|t)$",
        [demand("^S$", "^t$", 90, id="z")],
        scope="group",
        trees=trees,
    )


def test_a_pruned_dead_member_is_refused_per_case(eligible_zero_service):
    # B-X fails; B's only row leads to Y-t (capacity 0), so S->B carries nothing alone
    # and group 1 is dead. WEIGHTED (caps 2:1) prunes S->B before black holes act, so
    # its third would spill into A (90 delivered instead of 60): refused.
    prep = z0()
    with pytest.raises(
        ValueError,
        match=r"forwarding_groups\.S\.groups\[1\]: case case-000000: "
        r"toward t, router S forwards this dead group's share differently",
    ):
        case_readings(prep, request("link", "^B\\|X$"))
    # Equal caps encode EQUAL, which keeps the member: half is lost on S->B.
    equal = z0((1, 1))
    assert delivered(case_readings(equal, request("link", "^B\\|X$"))["computed"]) == [
        1
    ]
    mask = case_mask(equal, links=["B|X|0"])
    assert lossy(equal, tables(equal, mask)["t"], "S", "t", 90, mask) == (
        45,
        {"S|B|0": 45},
    )


def test_the_refusal_names_the_dead_group_whose_member_pruning_removes(
    eligible_zero_service,
):
    # Groups {S->A}, {S->B}, {S->C} with shares 1, 2, 3. A-t and B-X fail: group 0's
    # member keeps a nominal continuation (black-holed, not pruned); group 1's S->B
    # leads only to Y-t of capacity 0, so WEIGHTED prunes it and its share spills.
    links = [
        ("S", "A", 100),
        ("A", "t", 100),
        ("S", "B", 100),
        ("B", "X", 100),
        ("X", "t", 100),
        ("B", "Y", 100, 2),
        ("Y", "t", 0),
        ("S", "C", 100),
        ("C", "t", 100),
    ]
    trees = {
        "s": tree("S", (1, [(1, "S|A|0")]), (2, [(1, "S|B|0")]), (3, [(1, "S|C|0")]))
    }
    prep = prepared(
        links,
        "^(A|B|C|X|Y)$",
        "^(S|t)$",
        [demand("^S$", "^t$", 60, id="z")],
        scope="group",
        trees=trees,
    )
    with pytest.raises(ValueError, match=r"forwarding_groups\.S\.groups\[1\]: "):
        case_readings(prep, request("link", "^(A\\|t|B\\|X)$"), ("computed",))


def test_a_dead_member_with_a_live_continuation_is_dropped_at_its_router(
    eligible_zero_service,
):
    # With B-Z-t live beside the zero-capacity Y-t, preparation keeps S->B; its black
    # hole drops the dead third, so 60 arrive (90 if the dead cap could pass via Z).
    prep = z0(extra=[("B", "Z", 100, 2), ("Z", "t", 100)])
    states = case_readings(prep, request("link", "^B\\|X$"))
    assert delivered(states["computed"]) == [2]  # H: units 1-2 to A, unit 3 to S->B
    mask = case_mask(prep, links=["B|X|0"])
    assert lossy(prep, tables(prep, mask)["t"], "S", "t", 90, mask) == (
        60,
        {"S|B|0": 30},
    )


def test_a_legal_weight_approximation_passes_the_check():
    # Root shares 1 : 2^-70 survive S-A1 as [2^62 - 2, 1] after apportionment; the
    # check compares with that integer row, so nothing is refused.
    prep = prepared(
        [("S", "A1", 100), ("S", "A2", 100), ("S", "B", 100)]
        + [(a, "T", 100) for a in ("A1", "A2", "B")],
        "^(A1|A2|B)$",
        "^(S|T)$",
        [demand("^S$", "^T$", 90, id="approx")],
        scope="group",
        trees={
            "g": tree(
                "S",
                (1, [(1, "S|A1|0"), (1, "S|A2|0")]),
                (Fraction(1, 2**70), [(1, "S|B|0")]),
            )
        },
    )
    table = tables(prep, case_mask(prep, links=["S|A1|0"]))["T"]
    assert row(prep, table, "S") == {"S|A2|0": 2**62 - 2, "S|B|0": 1}
    assert table.approximations
    assert delivered(case_readings(prep, request("link", "^S\\|A1$"))["computed"]) == [
        90
    ]


# --- repair against converged ------------------------------------------------------------------------------------


def test_group_computation_and_installed_delivery_read_different_routes():
    # B-Y1 fails. Converged: B reroutes via Y2, both groups live, 100. Repair: B's
    # nominal route is gone, so group {S->B} is dead (LOSSLESS 1). Stale drops 50.
    prep = prepared(
        [
            ("S", "A", 100),
            ("S", "B", 100),
            ("A", "t", 100),
            ("B", "Y1", 100),
            ("Y1", "t", 100),
            ("B", "Y2", 100, 2),
            ("Y2", "t", 100),
        ],
        "^(A|B|Y1|Y2)$",
        "^(S|t)$",
        [demand("^S$", "^t$", 100, id="s")],
        scope="group",
        trees={"s": tree("S", (1, [(1, "S|A|0")]), (1, [(1, "S|B|0")]))},
    )
    states = case_readings(prep, request("link", "^B\\|Y1$"))
    assert [delivered(states[s]) for s in TABLE_READINGS] == [[100], [50]]
    assert states["computed"].dead_caps == ()


NH_LINKS = [
    ("S", "A", 100),
    ("S", "B", 100),
    ("A", "M", 100),
    ("A", "N", 100),
    ("M", "T", 60),
    ("N", "T", 60),
    ("B", "T", 100),
]


@pytest.mark.parametrize("scope", ["next_hop", "all_routers"])
def test_installed_table_uses_the_nominal_weights_instead_of_solving_again(scope):
    # M-T fails. Converged recomputes S's split (A alone 60 via N, B 100): 160 fit.
    # Repair replays the nominal 1:1 without A's M branch: A's 80 meet N-T 60, so
    # LOSSLESS admits 120. Stale replays 1:1 at 160: B delivers 80, and A's 80 split
    # by A's nominal row with the M part dropped on M->T (next_hop 40:40; all_routers
    # the nominal solve's flows).
    prep = prepared(
        NH_LINKS,
        "^(A|B|M|N)$",
        "^(S|T)$",
        [demand("^S$", "^T$", 160, id="s")],
        scope=scope,
    )
    nominal = row(prep, table(prep, "T"), "A")
    via_n = Fraction(80 * nominal["A|N|0"], nominal["A|M|0"] + nominal["A|N|0"])
    assert via_n.denominator == 1
    states = case_readings(prep, request("link", "^M\\|T$"))
    assert [delivered(states[s]) for s in TABLE_READINGS] == [[160], [80 + int(via_n)]]


@pytest.mark.parametrize("scope", ["next_hop", "all_routers"])
def test_programmed_sets_accept_failure_policies_with_tables_per_case(scope):
    prep = dom4(scope)
    states = case_readings(prep, request("link", "^(S\\|B|B\\|Y1)$"))
    assert delivered(states["computed"]) == [100, 100]
    assert states["computed"].dead_caps is None
    table = tables(prep, case_mask(prep, links=["S|B|0", "B|Y1|0"]))["t"]
    assert set(row(prep, table, "S")) == {"S|A|0"}


def test_the_controller_key_stays_the_nominal_tables():
    prep = r30()
    query = PlacementQuery("d")
    nominal = prep.rosters[query.demands].controller_tables
    failed = query.run(
        prep, cases=explicit_cases(prep, request("link", "^S\\|A1$")), workers=1
    )
    assert failed._prepared.rosters["d"].controller_tables == nominal


# --- the TARGET-INPUTS fixture ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rule", "units", "converged_drop", "stale_drop", "group"),
    [
        (
            ("link", "^DC_A\\|A1$"),
            0,
            "DC_A|A1|0",
            "DC_A|A1|0",
            0,
        ),
        (("link", "^A2\\|B2$"), 1, "DC_A|A2|0", "A2|B2|0", 1),
        (("node", "^B1$"), 0, "DC_A|A1|0", "A1|B1|0", 0),
    ],
)
def test_target_fixture_states(rule, units, converged_drop, stale_drop, group):
    # q = 1/64: 100 is 6,400 units, half on each group. The dead group's 3,200 units
    # are dropped on its own uplink in converged (a member black hole) and where they
    # meet the failure in stale. LOSSLESS stops at RR's first dead unit: DC_A->A1
    # first gives 0; A2 dead gives 1 unit.
    prep = fixture("group", volume=100)
    states = case_readings(prep, rule)
    result = states["computed"].rows[0].result
    assert (result.admitted, result.unadmitted) == (units, 6400 - units)
    assert states["computed"].dead_caps == (
        dead(prep, "DC_B", "DC_A", group, Fraction(1, 2)),
    )
    stale = states["installed"].rows[0].result
    topology = prep._topology
    assert stale.delivered == 3200
    assert {
        labels(prep.network)[topology.edge_refs[int(e)].link]: u
        for e, u in stale.edge_drops
        if u
    } == {stale_drop: 3200}
    ds = prep.rosters["d"]
    pattern = explicit_cases(prep, rule)[1]
    mask = ngc.Eligibility.intersect(
        topology.disabled,
        topology.graph.eligibility(
            excluded_nodes=pattern.nodes,
            excluded_edges=topology.link_edges[list(pattern.links)].ravel(),
        ),
    )
    table = prep.rosters["d"]._setup.case_tables(topology, ds, mask, context="c")[
        "DC_B"
    ]
    endpoints = ds._demands[0].endpoints
    config = prep.rosters["d"]._setup.leaf_config(topology, table, endpoints, mask)
    config = ngc.FlowPolicyConfig(routing=config.routing, admission=ngc.Admission.LOSSY)
    result = ngc.evaluate_demand(
        topology.graph,
        [topology.node_id_by_name["DC_A"]],
        [topology.node_id_by_name["DC_B"]],
        ngc.EvaluationOptions(config, offer=6400),
    )
    assert result.delivered == 3200
    assert {
        labels(prep.network)[topology.edge_refs[int(e)].link]: u
        for e, u in result.edge_drops
        if u
    } == {converged_drop: 3200}


# --- refusal and edges -------------------------------------------------------------------------------------------

STACKED = [
    ("S", "U", 30),
    ("S", "C", 10),
    ("U", "A", 10),
    ("U", "B", 20),
    ("A", "T", 10),
    ("B", "T", 20),
    ("C", "T", 10),
]
STACKED_TREES = {
    "s": tree("S", (1, [(1, "S|U|0")]), (1, [(1, "S|C|0")])),
    "u": tree("U", (1, [(1, "U|A|0")]), (1, [(1, "U|B|0")])),
}


def test_group_states_refuse_a_programmed_router_inside_the_domain():
    demands = [demand("^S$", "^T$", 40, id="s"), demand("^U$", "^T$", 1, id="u")]
    prep = prepared(
        STACKED, "^(U|A|B|C)$", "^(S|T)$", demands, scope="group", trees=STACKED_TREES
    )
    text = r"forwarding_groups.U: router U is inside routing.igp_domain"
    with pytest.raises(ValueError, match="unknown link"):
        PlacementQuery("d").run(
            prep, cases=(Case(links=(len(prep.network.link_source),)),)
        )
    with pytest.raises(ValueError, match=text):
        case_readings(prep, request("link", r"^S\|C$"), ("computed",))
    # A domain router programmed toward the second destination only.
    two = [
        ("S", "U", 100),
        ("U", "A", 100),
        ("U", "B", 100),
        ("A", "t1", 100),
        ("B", "t1", 100),
        ("A", "t2", 100),
        ("B", "t2", 100),
    ]
    trees = {
        "s": tree("S", (1, [(1, "S|U|0")])),
        "u": tree("U", (1, [(1, "U|A|0")]), (1, [(1, "U|B|0")])),
    }
    second = prepared(
        two,
        "^(U|A|B)$",
        "^(S|t1|t2)$",
        [demand("^S$", "^t1$", 10, id="s1"), demand("^U$", "^t2$", 10, id="u2")],
        scope="group",
        trees=trees,
    )
    with pytest.raises(ValueError, match=text):
        case_readings(second, request("link", "^A\\|t1$"), ("computed",))
    assert delivered(
        case_readings(prep, request("link", r"^C\|T$"), ("installed",))["installed"]
    )
    base = PlacementQuery("d").run(prep, workers=1)
    assert len(base.cases) == 1
    hop = prepared(STACKED, "^(U|A|B|C)$", "^(S|T)$", demands)
    assert delivered(case_readings(hop, request("link", r"^C\|T$"))["computed"])


def test_a_dead_group_keeps_only_its_nominally_live_leaves(eligible_zero_service):
    # Group 1 = {S->B, S->D}; S->D reaches t only over D-t of capacity 0, so its
    # nominal weight is 0. With B-t failed group 1 is dead and keeps S->B alone
    # within its cap: LOSSY, 50 of 100 are dropped on S->B.
    links = [
        ("S", "A", 100),
        ("A", "t", 100),
        ("S", "B", 100),
        ("B", "t", 100),
        ("S", "D", 100),
        ("D", "t", 0),
    ]
    trees = {"s": tree("S", (1, [(1, "S|A|0")]), (1, [(1, "S|B|0"), (1, "S|D|0")]))}
    prep = prepared(
        links,
        "^(A|B|D)$",
        "^(S|t)$",
        [demand("^S$", "^t$", 100, id="a")],
        scope="group",
        trees=trees,
    )
    failures = request("link", "^B\\|t$")
    cap = (dead(prep, "t", "S", 1, Fraction(1, 2)),)
    ordered = case_readings(prep, failures, ("computed",))["computed"]
    assert (delivered(ordered), ordered.dead_caps) == ([1], cap)
    mask = case_mask(prep, links=["B|t|0"])
    assert lossy(prep, tables(prep, mask)["t"], "S", "t", 100, mask) == (
        50,
        {"S|B|0": 50},
    )


def test_every_destinations_dead_caps_reach_the_state():
    # Two destinations behind one domain; S has groups {S->A} and {S->B}. With B-t2
    # failed only the t2 table has a dead group.
    links = [
        ("S", "A", 100),
        ("S", "B", 100),
        ("A", "t1", 100),
        ("B", "t1", 100),
        ("A", "t2", 100),
        ("B", "t2", 100),
    ]
    trees = {"s": tree("S", (1, [(1, "S|A|0")]), (1, [(1, "S|B|0")]))}
    prep = prepared(
        links,
        "^(A|B)$",
        "^(S|t1|t2)$",
        [demand("^S$", "^t1$", 100, id="one"), demand("^S$", "^t2$", 100, id="two")],
        scope="group",
        trees=trees,
    )
    states = case_readings(prep, request("link", "^B\\|t2$"), ("computed",))
    assert states["computed"].dead_caps == (dead(prep, "t2", "S", 1, Fraction(1, 2)),)


def test_local_repair_does_not_prune_a_different_routers_members():
    # B splits over B-Y-V-t and B-Z-W-t. With W-t failed, repair prunes Z-W and then
    # B->Z (two levels); B keeps B->Y, so group 0 stays live: nothing is lost.
    links = [
        ("S", "B", 100),
        ("B", "Y", 100),
        ("Y", "V", 100),
        ("V", "t", 100),
        ("B", "Z", 100),
        ("Z", "W", 100),
        ("W", "t", 100),
        ("S", "C", 100),
        ("C", "t", 100),
    ]
    trees = {"s": tree("S", (1, [(1, "S|B|0")]), (1, [(1, "S|C|0")]))}
    prep = prepared(
        links,
        "^(B|C|V|W|Y|Z)$",
        "^(S|t)$",
        [demand("^S$", "^t$", 100, id="s")],
        scope="group",
        trees=trees,
    )
    failures = request("link", "^W\\|t$")
    states = case_readings(prep, failures, repair=True)
    assert delivered(states["computed"]) == [100]
    assert delivered(states["installed"]) == [75]


def test_a_failed_destination():
    prep = r30()
    states = case_readings(prep, request("node", "^T$"))
    for name in ("computed",):
        result = states[name].rows[0].result
        assert (result.admitted, result.termination) == (0, ngc.Termination.NO_ROUTE)
        assert states[name].dead_caps == ()
    stale = states["installed"].rows[0].result
    topology = prep._topology
    assert stale.delivered == 0
    assert {
        labels(prep.network)[topology.edge_refs[int(e)].link]: u
        for e, u in stale.edge_drops
        if u
    } == {f"A{i}|T|0": 75 for i in (1, 2, 3, 4)}


def test_a_nested_dead_group_keeps_its_children_within_its_cap():
    # Group 0's children 1:2 inside its half: S's row 2:4:3:3 (sixths and quarters).
    trees = {
        "s": tree(
            "S",
            (1, [(1, "S|A1|0"), (2, "S|A2|0")]),
            (1, [(1, "S|A3|0"), (1, "S|A4|0")]),
        )
    }
    prep = r30(trees=trees)
    states = case_readings(prep, request("link", "^S\\|A[12]$"))
    assert states["computed"].dead_caps == (dead(prep, "T", "S", 0, Fraction(1, 2)),)
    mask = case_mask(prep, links=["S|A1|0", "S|A2|0"])
    table = tables(prep, mask)["T"]
    assert row(prep, table, "S") == {"S|A1|0": 2, "S|A2|0": 4, "S|A3|0": 3, "S|A4|0": 3}
    # H(300, [2, 4, 3, 3]) = 50, 100, 75, 75; the first two are dropped.
    assert lossy(prep, table, "S", "T", 300, mask) == (
        150,
        {"S|A1|0": 50, "S|A2|0": 100},
    )


def test_an_interior_node_failure_in_a_group_table():
    # Node B fails: S's group {S->B} is dead (kept and dropped on S->B); U has no
    # member left and leaves its demand's roster.
    prep = dom4()
    states = case_readings(prep, request("node", "^B$"))
    s, u = (row.result for row in states["computed"].rows)
    assert s.admitted == 1
    assert (u.admitted, u.unadmitted, u.termination) == (
        0,
        100,
        ngc.Termination.NO_ROUTE,
    )
    assert states["computed"].dead_caps == (dead(prep, "t", "S", 1, Fraction(1, 2)),)


def test_a_zero_share_group_whose_member_fails_changes_nothing():
    links = R30_LINKS + [("S", "A5", 100, 1), ("A5", "T", 100, 2)]
    trees = {
        "s": tree(
            "S",
            (1, [(1, "S|A1|0"), (1, "S|A2|0")]),
            (1, [(1, "S|A3|0"), (1, "S|A4|0")]),
            (0, [(1, "S|A5|0")]),
        )
    }
    prep = r30(links, trees)
    states = case_readings(prep, request("link", "^S\\|A[125]$"))
    assert [delivered(states[s]) for s in TABLE_READINGS] == [[0], [150]]
    assert states["computed"].dead_caps == (dead(prep, "T", "S", 0, Fraction(1, 2)),)


def test_dead_caps_reach_the_wire_on_converged_only():
    prep = r30()
    rule = request("link", "^S\\|A[12]$")
    base, cut = explicit_cases(prep, rule)
    visible = PlacementQuery("d").run(prep, cases=(base, cut), workers=1)
    assert visible.dead_caps[0] == ()
    assert visible.dead_caps[1] == (dead(prep, "T", "S", 0, Fraction(1, 2)),)
    states = case_readings(prep, rule)
    assert states["installed"].dead_caps is None
    assert states["computed"].failure is None


@pytest.mark.parametrize(
    ("failed", "expected"),
    [
        # g1 (share 2) keeps its cap 120; its survivor A2 carries 100; stale loses A1's 60.
        ("^S\\|A1$", [[280], [240], [275]]),
        # g1 dead: its 120 dropped at S, nothing spilled to g2's 180.
        ("^S\\|A[12]$", [[180], [180], [200]]),
        # g2 (share 3) keeps 180; A4 carries 100; stale loses A3's 90.
        ("^S\\|A3$", [[220], [210], [272]]),
    ],
)
def test_unequal_group_shares_keep_caps_under_convergence(failed, expected):
    # Router S, groups g1 share 2 {S-A1, S-A2} and g2 share 3 {S-A3, S-A4}, every link
    # 100, LOSSY offer 300 (the fixed-program simultaneous question), q = 1. Nominal:
    # g1 120 (60 + 60), g2 180 (90 + 90), all delivered.
    trees = {
        "s": tree(
            "S",
            (2, [(1, "S|A1|0"), (1, "S|A2|0")]),
            (3, [(1, "S|A3|0"), (1, "S|A4|0")]),
        )
    }
    prep = r30(trees=trees)
    case = explicit_cases(prep, request("link", failed))[1]
    mask = prep._topology.graph.eligibility(
        excluded_edges=prep._topology.link_edges[list(case.links)].ravel()
    )
    table = tables(prep, mask)["T"]
    assert lossy(prep, table, "S", "T", 300, mask)[0] == expected[0][0]
    assert (
        delivered(
            case_readings(prep, request("link", failed), ("installed",))["installed"]
        )
        == expected[1]
    )
