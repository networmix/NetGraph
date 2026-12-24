"""Compare automatic resolution with fixed units on the same controller networks.

Every question is prepared with automatic q (precision 0.001), as declared. The
oracles share no code with the product: round robin over a source's members in
EdgeId order (ECMP excludes an explicitly zero-capacity member), highest averages over explicit
or flattened weights (a zero-capacity member has weight 0). Values at declared q = 1, 1/128 or 1/4096 are kept as labelled comparisons.
"""

import math
from fractions import Fraction

import netgraph_core as ngc
import pytest

import ngraph as ng
from ngraph import DirectedLink, Flow, ForwardingModel, ShortestPaths
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model.demand import Demand
from tests.controller.helpers import (
    delivered,
    demand,
    labels,
    network,
    plain_network,
    prepared,
    tree,
)
from tests.controller.test_parallel_planes import bound, ebb, ebb_links, planes
from tests.controller.test_tables import WCMP_SCOPE
from tests.forwarding_inputs import declared
from tests.prepared import prepare

ECMP, ECMP_LOSSY = (
    ng.ForwardingModel(ng.ShortestPaths()),
    ng.ForwardingModel(ng.ShortestPaths(), admission="none"),
)
IDEAL = {"S1": 3200, "S2": 2400, "S3": 3125, "S4": 3100, "S5": 3000, "S6": 2125}

# Each EBB fixture has 66 physical nodes and 96 links: L=258, floor=133/2.
# Positive minimum capacities are 100, 50, 25, 100, 50, 25.
# Native and controller leaves use the floor.
NATIVE_Q = {
    "S1": 1 / 1024,
    "S2": 1 / 2048,
    "S3": 1 / 4096,
    "S4": 1 / 1024,
    "S5": 1 / 2048,
    "S6": 1 / 4096,
}


def rr(x, k):
    return [x // k + (1 if i < x % k else 0) for i in range(k)]


def highest_averages(total, weights):
    w_sum = sum(weights)
    shares = [total * w // w_sum if w_sum else 0 for w in weights]
    for _ in range(total - sum(shares)):
        best = max(
            (i for i, w in enumerate(weights) if w),
            key=lambda i: (Fraction(weights[i], shares[i] + 1), -i),
        )
        shares[best] += 1
    return shares


def largest(fits, high):
    lo, hi = 0, high
    while lo < hi:
        mid = (lo + hi + 1) // 2
        lo, hi = (mid, hi) if fits(mid) else (lo, mid - 1)
    return lo


def chain_minima(state, q):
    """DC_A's 32 members' chain minimums in units, in device order (DC_A's EdgeId order)."""
    caps = {(u, v): c for u, v, c, *_ in ebb_links(state)}
    out = []
    for p in range(8):
        for i in range(4):
            a, b = f"A{p}{i}", f"B{p}{i}"
            low = min(caps[("DC_A", a)], caps[(a, b)], caps[(b, "DC_B")])
            out.append(int(Fraction(low) / Fraction(q)))
    return out


def physical(units, q):
    return Fraction(units) * Fraction(q)


def native_ebb(state, policy, volume):
    prep = plain_network(
        ebb_links(state), (demand("^DC_A$", "^DC_B$", volume, policy),)
    )
    rows = PlacementQuery("d").run(prep, workers=1)
    return int(rows.delivered[0, 0]), prep._topology.q


@pytest.mark.parametrize(
    ("state", "q", "figure", "q1"),
    [
        ("S2", 1 / 2048, Fraction(204801, 128), 1616),
        ("S5", 1 / 2048, Fraction(409601, 256), 1608),
    ],
)
def test_native_ecmp_lossless_at_automatic_resolution(state, q, figure, q1):
    units, chosen = native_ebb(state, ECMP, 10000)
    minima = chain_minima(state, chosen)
    assert chosen == q
    assert units == largest(
        lambda x: all(a <= c for a, c in zip(rr(x, 32), minima, strict=True)),
        sum(minima) + 32,
    )
    # 1600 plus one unit for each strong member ahead of the first weak one (16 in S2, 8 in S5).
    assert physical(units, chosen) == figure
    assert native_ebb_q1(state, ECMP, 10000) == q1


def native_ebb_q1(state, policy, volume):
    prep = plain_network(
        ebb_links(state), (demand("^DC_A$", "^DC_B$", volume, policy),), 1
    )
    rows = PlacementQuery("d").run(prep, workers=1)
    return int(rows.delivered[0, 0])


def test_native_ecmp_s4_excludes_its_zero_member_at_automatic_resolution():
    units, q = native_ebb("S4", ECMP, 10000)
    # The 31 remaining equal chains each carry 100.
    assert (q, units, physical(units, q)) == (1 / 1024, 3100 * 1024, 3100)
    units, q = native_ebb("S4", ECMP_LOSSY, 3100)
    assert (q, units, physical(units, q)) == (1 / 1024, 3100 * 1024, 3100)
    assert (
        native_ebb_q1("S4", ECMP, 10000),
        native_ebb_q1("S4", ECMP_LOSSY, 3100),
    ) == (3100, 3100)


def test_wcmp_scope_native_ecmp_at_automatic_resolution():
    prep = plain_network(WCMP_SCOPE, (demand("^DC$", "^DCB$", 10000, ECMP),))
    q = Fraction(prep._topology.q)
    units = delivered(prep)[0]["d|0|0"]
    # QA1 (third uplink) halves its arrival onto the 20-link: x = 4 (40/q + 1) + 2 units.
    assert (q, units) == (Fraction(1, 1024), int(4 * (40 / q + 1) + 2))
    assert physical(units, q) == 160 + 6 * q


def raw_plane(state, volume, admission, resolution=None):
    links = ebb_links(state)
    caps = {(u, v): c for u, v, c, *_ in links}
    plane = [
        sum(
            min(
                caps[("DC_A", f"A{p}{i}")],
                caps[(f"A{p}{i}", f"B{p}{i}")],
                caps[(f"B{p}{i}", "DC_B")],
            )
            for i in range(4)
        )
        for p in range(8)
    ]
    physical = network(links)
    by_name = {label: i for i, label in enumerate(physical.node_names)}
    weights = []
    for i, (src, dst) in enumerate(
        zip(physical.link_source, physical.link_target, strict=True)
    ):
        u, v = physical.node_names[src], physical.node_names[dst]
        weights.append(
            (DirectedLink(i, int(src)), plane[int(v[1])] if u == "DC_A" else 1)
        )
    policy = ForwardingModel(
        ShortestPaths(allocation="weighted", edge_weights="raw"),
        admission,
        weights={"raw": tuple(weights)},
    )
    traffic = Demand(
        "d",
        volume,
        Flow((by_name["DC_A"],), (by_name["DC_B"],)),
        forwarding=declared(policy),
    )
    prep = prepare(
        physical,
        demands={"d": (traffic,)},
        units=UnitsSettings("auto" if resolution is None else resolution),
    )
    result = PlacementQuery("d").run(prep, workers=1)
    q = prep._topology.q
    minima = chain_minima(state, q)
    weights = [plane[p] if minima[p * 4 + i] else 0 for p in range(8) for i in range(4)]
    return (
        int(result.delivered[0, 0]),
        q,
        minima,
        weights,
    )


@pytest.mark.parametrize(
    ("state", "q", "figure", "q1"),
    [
        ("S3", 1 / 32, Fraction(30780, 32), 968),
        ("S6", 1 / 32, Fraction(20920, 32), 648),
        ("S4", 1 / 8, 3025, 3025),
    ],
)
def test_raw_plane_weights_lossless_at_automatic_resolution(state, q, figure, q1):
    units, chosen, minima, weights = raw_plane(state, 10000, "controlled")
    assert chosen == NATIVE_Q[state]
    assert units == largest(
        lambda x: all(
            a <= c for a, c in zip(highest_averages(x, weights), minima, strict=True)
        ),
        sum(minima),
    )
    coarse, coarse_q, _, _ = raw_plane(state, 10000, "controlled", resolution=q)
    assert coarse_q == q and physical(coarse, coarse_q) == figure


def test_raw_plane_s4_lossy_at_automatic_resolution():
    units, q, minima, weights = raw_plane("S4", 3100, "none")
    offer = int(Fraction(3100) / Fraction(q))
    assert units == sum(
        min(a, c) for a, c in zip(highest_averages(offer, weights), minima, strict=True)
    )
    assert q == NATIVE_Q["S4"]
    coarse, coarse_q, _, _ = raw_plane("S4", 3100, "none", resolution=1 / 16)
    assert (coarse_q, physical(coarse, coarse_q)) == (1 / 16, Fraction(48490, 16))


@pytest.mark.parametrize(
    ("members", "groups", "volume", "carried"),
    [
        (3, [(1, [0]), (1, [1, 2])], 2, [1, Fraction(1, 2), Fraction(1, 2)]),
        (11, [(1, [0]), (1, list(range(1, 11)))], 10, [5] + [Fraction(1, 2)] * 10),
    ],
)
def test_groups_a_and_b_at_automatic_resolution(members, groups, volume, carried):
    links = [("S", "X", 10)] * members + [("X", "T", 200)]
    prep = prepared(
        links,
        "^X$",
        "^(S|T)$",
        [demand("^S$", "^T$", volume)],
        scope="group",
        q="auto",
        trees={
            "g": tree(
                "S",
                *[(share, [(1, f"S|X|{i}") for i in index]) for share, index in groups],
            )
        },
    )
    _, analysis = delivered(prep, outputs=ngc.OutputOptions(edge_flows=True))
    flows = analysis.outputs.edge_flows.links[0, 0]
    q = Fraction(prep._topology.q)
    units = [
        int(flows[labels(prep.network).index(f"S|X|{i}"), 0]) for i in range(members)
    ]
    flat = [Fraction(share, len(index)) for share, index in groups for _ in index]
    scale = 1
    for f in flat:
        scale = scale * f.denominator // math.gcd(scale, f.denominator)
    assert q == (Fraction(1, 512) if members == 3 else Fraction(1, 1024))
    assert units == highest_averages(int(volume / q), [int(f * scale) for f in flat])
    assert [physical(u, q) for u in units] == carried


def test_groups_c_and_d_at_automatic_resolution():
    c = ebb(
        "S2",
        scope="group",
        trees={"planes": planes([2] * 4 + [1] * 4)},
        volume=2400,
        q="auto",
    )
    assert (c._topology.q, physical(delivered(c)[0]["d|0|0"], c._topology.q)) == (
        1 / 2048,
        2400,
    )
    units, q = bound(
        ebb("S4", scope="group", trees={"planes": planes(omit_dead=True)}, q="auto")
    )
    assert (q, physical(units, q)) == (1 / 1024, 2400)
