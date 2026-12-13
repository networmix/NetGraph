"""Hand-owned eligible trees check integer, physical and identity propagation."""

from copy import deepcopy
from dataclasses import dataclass, replace
from fractions import Fraction
from math import ceil

import pytest

import ngraph as t3api
from ngraph import Flow, ForwardingModel, PinnedRoutes, RouteSpec
from ngraph.analysis.demands import leaf_amounts, scaled_expansion, typed_plans
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand, Split, Unplaced
from tests.forwarding_inputs import declared
from tests.prepared import link_columns, prepare

_ECMP = t3api.ForwardingModel(t3api.ShortestPaths())


@dataclass(frozen=True)
class Leaf:
    sources: tuple = ()
    targets: tuple = ()
    reason: str | None = None


def pair(s, t):
    return Leaf((s,), (t,))


EMPTY = Leaf(reason="empty_selection")
SELF = Leaf(reason="self_pair")
FILTERED = Leaf(reason="filtered")
NODES = {
    "A": {"attrs": {"g": "x", "sg": "x", "tg": "y"}},
    "B": {"attrs": {"g": "y", "sg": "y", "tg": "z"}},
    "C": {"attrs": {"g": "y", "sg": "z", "tg": "z"}},
    "D": {"attrs": {"g": "z", "sg": "w", "tg": "w"}},
}


def case(
    source,
    target,
    tree,
    *,
    mode="pairwise",
    gm="flatten",
    volume=11,
    nodes=NODES,
    **extra,
):
    return (
        {
            "network": {
                "nodes": deepcopy(nodes),
                "links": [
                    {"source": s, "target": t, "capacity": 100, "cost": i + 1}
                    for i, (s, t) in enumerate(
                        zip(nodes, list(nodes)[1:], strict=False)
                    )
                ],
            },
            "demands": {
                "d": [
                    dict(
                        source=source,
                        target=target,
                        mode=mode,
                        group_mode=gm,
                        volume=volume,
                        **extra,
                    )
                ]
            },
        },
        tree,
    )


CASES = {}
for mode in ("combine", "pairwise"):
    for gm in ("flatten", "per_group", "group_pairwise"):
        reason = FILTERED if gm == "group_pairwise" else SELF
        CASES[f"{mode}_{gm}_self"] = case("^(A)$", "^(A)$", [reason], mode=mode, gm=gm)
        CASES[f"{mode}_{gm}_distinct"] = case(
            "^(A)$",
            "^(B)$",
            [EMPTY if gm == "per_group" and mode == "pairwise" else pair("A", "B")],
            mode=mode,
            gm=gm,
        )
CASES.update(
    {
        "matrix4": case(
            "^([ABCD])$",
            "^([ABCD])$",
            [[pair(s, t) for s in "ABCD" for t in "ABCD" if s != t]],
            volume=120,
        ),
        "odd_matrix2": case(
            "^([AB])$", "^([AB])$", [[pair("A", "B"), pair("B", "A")]], volume=5
        ),
        "per_group_mixed": case(
            {"path": "^[AB]$", "group_by": "g"},
            {"path": "^[AC]$", "group_by": "g"},
            [[[pair("B", "C")]]],
            gm="per_group",
        ),
        "per_group_combine_mixed": case(
            {"path": "^[AB]$", "group_by": "g"},
            "^A$",
            [[pair("B", "A")]],
            mode="combine",
            gm="per_group",
        ),
        "same_label_distinct_nodes": case(
            {"path": "^B$", "group_by": "g"},
            {"path": "^C$", "group_by": "g"},
            [FILTERED],
            gm="group_pairwise",
        ),
        "distinct_label_self_and_live": case(
            {"path": "^A$", "group_by": "sg"},
            {"path": "^[AB]$", "group_by": "tg"},
            [[[pair("A", "B")]]],
            gm="group_pairwise",
        ),
        "group_pairs_odd": case(
            "^([AB])$",
            "^([AB])$",
            [[[pair("A", "B")], [pair("B", "A")]]],
            gm="group_pairwise",
            volume=5,
        ),
        "group_pairwise_combine_odd": case(
            "^([AB])$",
            "^([AB])$",
            [[pair("A", "B"), pair("B", "A")]],
            mode="combine",
            gm="group_pairwise",
            volume=5,
        ),
        "empty_all": case("^missing$", "^B$", [EMPTY]),
        "expand_empty": case(
            "^${s}$",
            "^C$",
            [[pair("A", "C")], EMPTY],
            expand={"vars": {"s": ["A", "missing"]}},
        ),
        "expand_zip_self": case(
            "^${s}$",
            "^${t}$",
            [SELF, [pair("B", "C")]],
            expand={"mode": "zip", "vars": {"s": ["A", "B"], "t": ["A", "C"]}},
        ),
        "zero_matrix": case(
            "^([AB])$", "^([AB])$", [[pair("A", "B"), pair("B", "A")]], volume=0
        ),
        "subquantum": case(
            "^([AB])$", "^([AB])$", [[pair("A", "B"), pair("B", "A")]], volume=0.25
        ),
        "nested_odd": case(
            {"path": "^[AB]$", "group_by": "sg"},
            {"path": "^[CD]$", "group_by": "tg"},
            [[[pair("A", "D")], [pair("A", "C")], [pair("B", "D")], [pair("B", "C")]]],
            gm="group_pairwise",
        ),
        "no_shared_labels": case("^(A)$", "^(B)$", [EMPTY], gm="per_group"),
        "disconnected": case("^A$", "^D$", [[pair("A", "D")]]),
        "zero_capacity": case("^A$", "^B$", [[pair("A", "B")]]),
        "disabled_group": case("^([AB])$", "^C$", [[pair("A", "C")]]),
    }
)
CASES["combine_per_group_empty_targets"] = case(
    "^([AB])$", "^missing$", [[EMPTY, EMPTY]], mode="combine", gm="per_group"
)
CASES["disconnected"][0]["network"]["links"] = []
CASES["zero_capacity"][0]["network"]["links"][0]["capacity"] = 0
CASES["disabled_group"][0]["network"]["nodes"]["B"]["disabled"] = True
for mode in ("combine", "pairwise"):
    for name, names, source, target, branches, volume in (
        (
            "multigroup",
            ("A1", "A2", "B1", "B2"),
            "^([AB])",
            "^([AB])",
            [(("A1", "A2"), ("B1", "B2")), (("B1", "B2"), ("A1", "A2"))],
            11,
        ),
        (
            "unequal",
            ("x1", "x2", "y1", "z1", "z2", "z3"),
            "^([xy])",
            "^([yz])",
            [
                (("x1", "x2"), ("y1",)),
                (("x1", "x2"), ("z1", "z2", "z3")),
                (("y1",), ("z1", "z2", "z3")),
            ],
            13,
        ),
    ):
        tree = [
            Leaf(s, t) if mode == "combine" else [pair(a, b) for a in s for b in t]
            for s, t in branches
        ]
        CASES[f"{mode}_{name}"] = case(
            source,
            target,
            [tree],
            mode=mode,
            gm="group_pairwise",
            volume=volume,
            nodes={n: {} for n in names},
        )


def fixture(
    document,
    trees,
    *,
    reverse=False,
    forwarding=_ECMP,
):
    rows = document["network"]
    names = tuple(rows["nodes"])
    if reverse:
        names = names[::-1]
    indices = {n: i for i, n in enumerate(names)}
    links = tuple(
        (indices[r["source"]], indices[r["target"]], r["capacity"], r["cost"])
        for r in rows["links"]
    )
    net = Network(
        names,
        *link_columns(links[::-1] if reverse else links),
    )

    def convert(tree):
        if isinstance(tree, Leaf):
            if tree.reason is not None:
                return Unplaced(tree.reason)
            source = tuple(indices[n] for n in tree.sources)
            target = tuple(indices[n] for n in tree.targets)
            return Flow(source, target)
        return Split(tuple(convert(child) for child in tree))

    volume = document["demands"]["d"][0]["volume"]
    demands = tuple(
        Demand(
            f"d|0|{i}" if len(trees) > 1 else "d|0",
            volume,
            convert(tree),
            forwarding=declared(forwarding),
        )
        for i, tree in enumerate(trees)
    )
    return net, demands


def oracle(tree, total, physical):
    """Only fixture-owned trees and Python arithmetic; no production helpers."""
    if isinstance(tree, Leaf):
        return [(tree, total, physical)]
    quotient, remainder = divmod(total, len(tree))
    return [
        row
        for i, child in enumerate(tree)
        for row in oracle(child, quotient + (i < remainder), physical / len(tree))
    ]


@pytest.mark.parametrize("name", CASES)
@pytest.mark.parametrize(
    "q,alpha,reverse", [(1, 1, False), (1, 4, True), (0.125, 2, True)]
)
def test_eligible_tree_exact_fields(name, q, alpha, reverse):
    document, trees = deepcopy(CASES[name])
    network, demands = fixture(document, trees, reverse=reverse)
    result = prepare(network, demands={"d": demands}, units=UnitsSettings(q))
    ds = result.rosters["d"]
    extended = prepare(
        result.network, units=UnitsSettings(result.q), demands={"late": demands}
    )
    rebound = extended.rosters["late"]
    assert rebound.accounting == ds.accounting
    assert rebound.leaves == ds.leaves
    assert tuple(parent.policy for parent in rebound._expansion_template) == tuple(
        parent.policy for parent in ds._expansion_template
    )
    assert [
        (row.id, row.endpoints, row.nominal_units, repr(row.config))
        for row in rebound._demands
    ] == [
        (row.id, row.endpoints, row.nominal_units, repr(row.config))
        for row in ds._demands
    ]
    amounts, accounting = scaled_expansion(ds, alpha, q)
    volume = document["demands"]["d"][0]["volume"]
    exact = Fraction(float(volume)) * Fraction(alpha) / Fraction(q)
    total = ceil(exact)

    def positions(tree, prefix=()):
        if isinstance(tree, list):
            return [
                leaf
                for i, child in enumerate(tree)
                for leaf in positions(child, (*prefix, i))
            ]
        return [prefix]

    expected_rows, expected_accounts, nominal = [], [], {}
    for i, tree in enumerate(trees):
        base = f"d|0|{i}" if len(trees) > 1 else "d|0"
        expected = oracle(tree, total, Fraction(float(volume)))
        nominal_exact = Fraction(float(volume)) / Fraction(q)
        nominal_total = ceil(nominal_exact)
        nominal.update(
            {
                f"{base}|{j}": units
                for j, (leaf, units, _) in enumerate(
                    oracle(tree, nominal_total, Fraction(float(volume)))
                )
                if leaf.reason is None
            }
        )
        physical = leaf_amounts(ds._expansion_template[i].root, volume)
        assert physical == {f"{base}|{j}": row[2] for j, row in enumerate(expected)}
        discards = []
        for j, (leaf, units, _) in enumerate(expected):
            identity = f"{base}|{j}"
            if leaf.reason:
                discards.append((positions(tree)[j], units, leaf.reason))
            else:
                expected_rows.append(
                    (identity, base, leaf.sources, leaf.targets, units)
                )
        expected_accounts.append(
            (
                base,
                total,
                total - sum(x[1] for x in discards),
                sum(x[1] for x in discards),
                discards,
            )
        )
        parent = ds._expansion_template[i]
        assert (
            parent.base_id,
            parent.declaration_ordinal,
            parent.physical_volume,
        ) == (base, i, volume)
    assert [
        (d.id, d.base_id, d.endpoints.sources, d.endpoints.destinations, amounts[d.id])
        for d in ds._demands
    ] == expected_rows
    assert dict(amounts) == {row[0]: row[4] for row in expected_rows}
    assert {d.id: d.nominal_units for d in ds._demands} == nominal
    assert all(type(v) is int for v in amounts.values())
    assert [
        (
            a.demand,
            a.declared,
            a.resolved,
            a.discarded,
            [(d.branch, d.units, d.reason) for d in a.discards],
        )
        for a in accounting
    ] == expected_accounts


def test_oracle_hand_controls():
    ab, ba = pair("A", "B"), pair("B", "A")
    assert [r[1] for r in oracle([ab, ba], 5, Fraction(5))] == [3, 2]
    assert [r[1] for r in oracle([[ab, ba], [ab, ba]], 11, Fraction(11))] == [
        3,
        3,
        3,
        2,
    ]
    assert [r[1] for r in oracle([ab, [ab, ba, ab]], 10, Fraction(10))] == [5, 2, 2, 1]
    assert [r[1] for r in oracle([ab, EMPTY], 5, Fraction(5))] == [3, 2]


@pytest.mark.parametrize(
    "name",
    [
        "combine_flatten_self",
        "pairwise_flatten_self",
        "same_label_distinct_nodes",
        "empty_all",
    ],
)
def test_whole_discard_roots_keep_zero_structure_and_full_scaled_volume(name):
    document, trees = deepcopy(CASES[name])
    document["demands"]["d"][0]["volume"] = 0
    net, demands = fixture(document, trees)
    zero = prepare(net, demands={"d": demands}, units=UnitsSettings(1)).rosters["d"]
    assert zero._demands == ()
    parent = zero._expansion_template[0]
    assert parent.root.id == "d|0|0" and parent.root.order == 0
    assert parent.root.endpoints is None
    expected_reason = CASES[name][1][0].reason
    assert parent.root.discard_reason == expected_reason
    assert [(s.branch, s.units, s.reason) for s in zero.accounting[0].discards] == [
        ((), 0, expected_reason)
    ]


@pytest.mark.parametrize(
    "constructor", ["Endpoints", "ExpansionLeaf", "ExpansionSplit", "_Expansion"]
)
def test_expansion_construction_failure_publishes_nothing_and_retry_is_identical(
    monkeypatch, constructor
):
    import ngraph.analysis.demands as module

    document, trees = deepcopy(CASES["odd_matrix2"])
    network, demands = fixture(document, trees)
    expected = typed_plans(network.node_names, "d", demands)
    original_nodes = network.node_names.tolist()
    original_links = network.link_source.tolist(), network.link_target.tolist()
    original_demands = demands
    make = getattr(module, constructor)

    def fail(*args, **kwargs):
        raise MemoryError("injected construction failure")

    with monkeypatch.context() as patch:
        patch.setattr(module, constructor, fail)
        with pytest.raises(MemoryError, match="injected construction failure"):
            typed_plans(network.node_names, "d", demands)
    assert typed_plans(network.node_names, "d", demands) == expected
    assert network.node_names.tolist() == original_nodes
    assert (
        network.link_source.tolist(),
        network.link_target.tolist(),
    ) == original_links
    assert demands == original_demands
    assert getattr(module, constructor) is make


@pytest.mark.parametrize("workers", [1, 2])
def test_failure_capacity_and_connectivity_never_reallocate_pair_shares(workers):
    document, trees = deepcopy(CASES["odd_matrix2"])
    document["network"]["links"] = []
    network, demands = fixture(document, trees)
    prep = prepare(network, demands={"d": demands}, units=UnitsSettings(1))
    ds = prep.rosters["d"]
    result = PlacementQuery(ds.name).run(prep, workers=workers)
    assert result.reference.tolist() == [3, 2]
    assert result.delivered.tolist() == [[0, 0]]
    assert [(d.id, d.nominal_units) for d in ds._demands] == [
        ("d|0|0", 3),
        ("d|0|1", 2),
    ]


def test_pruned_combined_branch_has_no_ingress_pool_or_budget():
    document, trees = deepcopy(CASES["per_group_combine_mixed"])
    network, demands = fixture(
        document,
        trees,
        forwarding=t3api.Mesh(
            "te-16", 16, t3api.CentralizedTE("optimized", prefer_headroom=True)
        ),
    )
    question = PlacementQuery("d")
    prep = prepare(
        network, demands={"d": demands}, queries=(question,), units=UnitsSettings(1)
    )
    ds = prep.rosters["d"]
    assert not prep._topology.pool_heads
    (demand,) = ds._demands
    assert (
        demand.id,
        demand.order,
        demand.nominal_units,
        demand.endpoints.sources,
        demand.endpoints.destinations,
    ) == ("d|0|0", 0, 11, ("B",), ("A",))
    assert demand.pool is None
    result = PlacementQuery(ds.name).run(prep, workers=1)
    assert result.reference.tolist() == [11]
    assert result.delivered.tolist() == [[11]]


def test_mixed_empty_branch_keeps_its_share_without_redistribution():
    from ngraph.analysis.demands import expand_units
    from ngraph.results import Endpoints, ExpansionLeaf, ExpansionSplit

    active = ExpansionLeaf("d|0", 0, Endpoints(("A",), ("B",)), None)
    empty = ExpansionLeaf("d|1", 1, None, "empty_selection")
    root = ExpansionSplit("root", (active, empty))
    assert expand_units(root, 5) == ((active, 3), (empty, 2))
    assert leaf_amounts(root, 5) == {"d|0": Fraction(5, 2), "d|1": Fraction(5, 2)}


def test_many_large_declarations_keep_python_totals_above_uint64():
    document, trees = deepcopy(CASES["odd_matrix2"])
    network, (demand,) = fixture(document, trees)
    demands = tuple(replace(demand, id=f"d|{i}", rate=2**61) for i in range(9))
    ds = prepare(network, demands={"d": demands}, units=UnitsSettings(1)).rosters["d"]
    assert [d.nominal_units for d in ds._demands] == [2**60] * 18
    assert sum(a.declared for a in ds.accounting) == 9 * 2**61 > 2**64
    assert sum(d.nominal_units for d in ds._demands) == 9 * 2**61
    assert all(
        type(a.declared) is int and a.discarded == 0 and a.discards == ()
        for a in ds.accounting
    )


def test_exclusion_does_not_hide_an_invalid_named_program():
    net = Network(("A", "B"), (0,), (1,), (10,), (1,))

    def prepared(route):
        model = ForwardingModel(
            PinnedRoutes((route,)), routes={"good": RouteSpec(nodes=(0, 1))}
        )
        spec = Demand("self", 11, Unplaced("self_pair"), forwarding=declared(model))
        return prepare(net, demands={"d": (spec,)}, units=UnitsSettings(1))

    with pytest.raises(ValueError, match="missing"):
        prepared("missing")
    result = prepared("good")
    assert result.rosters["d"]._demands == ()
    assert [
        (s.branch, s.units, s.reason)
        for s in result.rosters["d"].accounting[0].discards
    ] == [((), 11, "self_pair")]
