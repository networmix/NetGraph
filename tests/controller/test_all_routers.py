"""all_routers: one native flow whose sources send in proportion to the demands."""

from fractions import Fraction

import netgraph_core as ngc
import pytest

import ngraph.analysis.controller as controller
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.results import WeightApproximation
from tests.controller.helpers import (
    delivered,
    demand,
    labels,
    physical_case,
    prepared,
    row,
    table,
)
from tests.prepared import direction_name, run_scale

# A and B share M; every path costs 3; the cut into t is 2.
MERGE_AT_M = [
    ("A", "M", 2),
    ("B", "M", 1),
    ("B", "X", 1, 2),
    ("M", "X", 1),
    ("M", "Y", 1),
    ("X", "t", 1),
    ("Y", "t", 1),
]
DOMAIN, EDGE = "^(M|X|Y)$", "^(A|B|Bp|C|t)$"
L = 1 << 62


def merge_at_m(*demands, q=1 / 8, links=MERGE_AT_M, **kwargs):
    return prepared(
        links, DOMAIN, EDGE, list(demands), scope="all_routers", q=q, **kwargs
    )


A2 = demand("^A$", "^t$", 2, id="a")
B1 = demand("^B$", "^t$", 1, id="b", priority=1)


def weights(prep, router, set_name="d"):
    return {link: w for link, _, w in row(prep, "t", router, set_name)}


def source_weights(prep, set_name="d"):
    (report,) = prep.rosters[set_name].controller_tables
    return {s.source: (s.nominal_physical, s.weight) for s in report.source_weights}


def test_one_weighted_solve_programs_every_router_on_the_walks():
    prep = merge_at_m(A2, B1)
    assert source_weights(prep) == {"A": (2, 2), "B": (1, 1)}
    # H(16, [2, 1]) = [11, 5]: B's 5 over B->X, A's 3 over M->X and 8 over M->Y.
    assert weights(prep, "M") == {"M|X|0": 3, "M|Y|0": 8}
    assert weights(prep, "B") == {"B|M|0": 0, "B|X|0": 5}
    assert weights(prep, "A") == {"A|M|0": 11}
    assert delivered(prep)[0] == {"a|0": 11, "b|0": 5}


def test_each_matrix_is_its_own_table():
    prep = merge_at_m(
        A2,
        B1,
        sets={
            "equal": [
                demand("^A$", "^t$", 1, id="a2"),
                demand("^B$", "^t$", 1, id="b2", priority=1),
            ]
        },
    )
    assert weights(prep, "M") == {"M|X|0": 3, "M|Y|0": 8}
    # Equal weights: A and B each 8 units, B over X, A over Y.
    assert weights(prep, "M", "equal") == {"M|X|0": 0, "M|Y|0": 8}
    assert delivered(prep, "equal")[0] == {"a2|0": 8, "b2|0": 8}


def test_the_vector_is_aggregated_before_rounding():
    prep = merge_at_m(
        demand("^(A|t)$", "^t$", 0.25, id="a", mode="pairwise"),
        demand("^B$", "^t$", 0.5, id="b"),
        q=1,
    )
    # At q=1 the units would be 0 and 1; the exact amounts give 1:2.
    assert source_weights(prep) == {"A": (Fraction(1, 4), 1), "B": (Fraction(1, 2), 2)}


@pytest.mark.parametrize(
    ("a", "b", "a_weight"),
    [(1000, Fraction(1, 10), 10000), (2**53 + 1, 1, 2**53 + 1)],
)
def test_source_weights_keep_exact_physical_amounts(a, b, a_weight):
    prep = merge_at_m(
        demand("^A$", "^t$", a, id="a"), demand("^B$", "^t$", b, id="b"), q=1
    )
    assert source_weights(prep) == {"A": (a, a_weight), "B": (b, 1)}
    assert prep.units_report.weight_approximations == ()
    _, analysis = delivered(prep)
    assert analysis._prepared.units_report.weight_approximations == ()


def test_a_multi_source_leaf_divides_over_its_sources_that_reach_t():
    links = [*MERGE_AT_M, ("Bp", "M", 1)]
    prep = merge_at_m(
        demand("^(A|Bp)$", "^t$", 2, id="ab"),
        B1,
        links=links,
        disabled_links=("Bp|M|0",),
    )
    # Bp has no eligible uplink: A carries the leaf's whole 2 (not 1 and 1).
    assert source_weights(prep) == {"A": (2, 2), "B": (1, 1), "Bp": (0, 0)}
    assert delivered(prep)[0] == {"ab|0": 11, "b|0": 5}
    repeated = merge_at_m(
        demand("^A$", "^t$", 0.5, id="a1"),
        demand("^A$", "^t$", 0.5, id="a2"),
        demand("^B$", "^t$", 1, id="b", priority=1),
    )
    assert source_weights(repeated) == {"A": (1, 1), "B": (1, 1)}


def test_self_pairs_take_no_nominal_source_share():
    prep = merge_at_m(demand("^(A|t)$", "^t$", 4, id="at", mode="pairwise"), B1)
    # A->t receives the whole 4; t->t takes no share.
    assert source_weights(prep) == {"A": (4, 4), "B": (1, 1)}
    accounting = prep.rosters["d"].accounting[0]
    assert accounting.discards == ()
    assert weights(prep, "M") == {"M|X|0": 5, "M|Y|0": 8}
    assert weights(prep, "A") == {"A|M|0": 13}
    assert weights(prep, "B") == {"B|M|0": 0, "B|X|0": 3}
    assert delivered(prep)[0] == {"at|0": 13, "b|0": 3}
    assert (
        accounting.declared,
        accounting.resolved,
        accounting.discarded,
    ) == (32, 32, 0)


@pytest.mark.parametrize("reverse", [False, True])
def test_exact_coprime_proportions_in_either_declaration_order(reverse):
    links = [(f"{p}{i}", "M", 10) for p, n in (("P", 3), ("Q", 7)) for i in range(n)]
    links += [("M", "X", 100), ("X", "t", 100)]
    three = demand("^P[0-2]$", "^t$", 1, id="three")
    seven = demand("^Q[0-6]$", "^t$", 1, id="seven", priority=1)
    prep = prepared(
        links,
        "^(M|X)$",
        "^(P\\d|Q\\d|t)$",
        [seven, three] if reverse else [three, seven],
        scope="all_routers",
    )
    found = source_weights(prep)
    assert {found[f"P{i}"][1] for i in range(3)} == {7}
    assert {found[f"Q{i}"][1] for i in range(7)} == {3}
    assert found["P0"][0] == Fraction(1, 3) and found["Q0"][0] == Fraction(1, 7)


def test_a_zero_volume_source_keeps_weight_zero_and_changes_nothing():
    links = [*MERGE_AT_M, ("C", "M", 1)]
    base = merge_at_m(A2, B1, links=links)
    zero = merge_at_m(A2, B1, demand("^C$", "^t$", 0, id="c", priority=2), links=links)
    # C's own uplink is listed with weight 0; every other router's row is unchanged.
    for router in ("A", "B", "M", "X", "Y"):
        assert weights(base, router) == weights(zero, router)
    assert row(base, "t", "C") is None and weights(zero, "C") == {"C|M|0": 0}
    assert source_weights(zero)["C"] == (0, 0)
    assert delivered(zero)[0] == {"a|0": 11, "b|0": 5, "c|0": 0}


def test_the_table_is_fixed_when_searching_scales():
    prep = merge_at_m(
        demand("^A$", "^t$", 0.25, id="a"), demand("^B$", "^t$", 0.5, id="b"), q=1
    )
    t = table(prep, "t")
    _, scaled = delivered(prep, scale=2.0)
    assert table(scaled._prepared, "t") is t
    (search,) = run_scale(MaxScaleQuery("d"), prep, probe_results=True)
    assert all(table(probe._prepared, "t") is t for probe in search.probes.values())
    # Proportions from rounded probe units would give [0, 1] at alpha 1.
    assert source_weights(prep) == {"A": (Fraction(1, 4), 1), "B": (Fraction(1, 2), 2)}


def test_source_weights_at_the_native_bound_are_apportioned_and_reported():
    prep = merge_at_m(
        demand("^A$", "^t$", 1000, id="a"), demand("^B$", "^t$", 0.1, id="b")
    )
    # 0.1 is 3602879701896397 / 2^55, so the exact weights are [125 * 2^58,
    # 3602879701896397]; over 2^62 - 1 units the floors are 4611224895937794123
    # and 461122489593779, and the one unit left goes to A's larger quotient.
    assert source_weights(prep) == {
        "A": (1000, 4611224895937794124),
        "B": (Fraction(0.1), 461122489593779),
    }
    error = Fraction(404628740251494852, 426034614033626905898254159925269)
    entry = WeightApproximation(("controller", "d", "t", "source", "B"), error)
    assert prep.units_report.weight_approximations == (entry,)
    _, analysis = delivered(prep)
    assert analysis._prepared.units_report.weight_approximations == (entry,)
    exact = merge_at_m(
        demand("^A$", "^t$", 1e6, id="a"), demand("^B$", "^t$", 1.0, id="b")
    )
    assert source_weights(exact) == {"A": (10**6, 10**6), "B": (1, 1)}
    assert exact.units_report.weight_approximations == ()


def test_the_source_entry_names_the_earlier_source_on_equal_errors():
    tiny = 2.0**-70
    prep = merge_at_m(
        demand("^A$", "^t$", 1.0, id="a"),
        demand("^B$", "^t$", tiny, id="b"),
        demand("^C$", "^t$", tiny, id="c", priority=2),
        links=[*MERGE_AT_M, ("C", "M", 1)],
    )
    # Exact [2^70, 1, 1]: B and C keep their reserved unit and share one error.
    assert {s: w for s, (_, w) in source_weights(prep).items()} == {
        "A": L - 3,
        "B": 1,
        "C": 1,
    }
    error = Fraction((1 << 70) - L + 3, L - 1)
    assert prep.units_report.weight_approximations == (
        WeightApproximation(("controller", "d", "t", "source", "B"), error),
    )


def test_an_all_zero_matrix_and_an_empty_support_are_distinct_outcomes():
    zero = merge_at_m(demand("^A$", "^t$", 0, id="a"), demand("^B$", "^t$", 0, id="b"))
    assert set(weights(zero, "M").values()) == {0}
    (unbounded,) = run_scale(MaxScaleQuery("d"), zero)
    assert unbounded.stop_reason == "unbounded" and unbounded.failure is None
    links = [("A", "M", 2), ("M", "C", 2), ("C", "t", 2)]
    empty = prepared(links, "^M$", EDGE, [A2], scope="all_routers")
    assert empty.rosters["d"].controller_tables[0].programmed == ()
    rows, analysis = delivered(empty)
    assert rows == {"a|0": 0}
    assert analysis.termination.tolist() == [[int(ngc.Termination.NO_ROUTE)]]


def test_a_coarse_quantum_is_a_different_answer():
    prep = merge_at_m(A2, B1, q=1)
    # H(2, [2, 1]) = [2, 0]: B's row carries nothing and B's demand finds no route.
    assert weights(prep, "B") == {"B|M|0": 0, "B|X|0": 0}
    assert delivered(prep)[0] == {"a|0": 2, "b|0": 0}


def test_only_routers_on_the_sources_walks_are_listed():
    links = [*MERGE_AT_M, ("C", "M", 1)]
    prep = merge_at_m(A2, B1, links=links)
    listed = [r.router for r in prep.rosters["d"].controller_tables[0].programmed]
    # C is a BGP-edge router with an uplink but no demand.
    assert listed == ["A", "B", "M", "X", "Y"]


def test_a_programming_error_in_the_weighted_solve_propagates(monkeypatch):
    planted = ValueError("planted")

    def refuse(*args, **kwargs):
        raise planted

    monkeypatch.setattr(controller.ngc, "evaluate_demand", refuse)
    with pytest.raises(ValueError) as error:
        merge_at_m(A2, B1)
    assert error.value is planted


def test_the_weighted_solve_has_complete_flows_and_stale_replays_it_unchanged():
    # One weighted solve H(16, [2, 1]) = [11, 5] at q = 1/8: B's 5 over B->X; A's 11 into
    # M, 3 to X and 8 to Y; X->t carries 5 + 3 = 8 and Y->t 8. Stale with M-Y failed
    # replays that program unchanged: M still sends 3 of A's 11 to X and drops 8 at the
    # failed link; B's 5 are unaffected.
    from ngraph import Forwarding, Outputs
    from ngraph.analysis.placement import PlacementQuery
    from tests.placement_fixture import placement_readings

    original = merge_at_m(A2, B1)
    net = original.network
    from ngraph.model._typed_network import Network

    network = Network(
        net.node_names,
        net.link_source,
        net.link_target,
        net.link_capacity,
        net.link_metric,
        node_local_repair=(False,) * len(net.node_names),
        routing_domains=net.routing_domains,
    )
    prep = merge_at_m(A2, B1)
    # This fixture keeps the same prepared roster and controller graph; the
    # installed program differs only in the explicit local reaction facts.
    from dataclasses import replace

    prep = replace(prep, network=network)
    refs = prep._topology.edge_refs
    wire_names = labels(prep.network)

    def flows(result):
        return {
            wire_names[refs[e].link]: int(v)
            for e, v in enumerate(result.edge_flows)
            if v and direction_name(prep.network, refs[e]) == "forward"
        }

    failure = physical_case(prep, links=("M|Y|0",))
    options = Outputs(edge_flows=True, forwarding=True, drops_by_edge=True)
    fitted = PlacementQuery("d").run(prep, workers=1, outputs=options)
    baseline = placement_readings(prep, "d", fitted).rows
    assert {r.id: r.result.delivered for r in baseline} == {"a|0": 11, "b|0": 5}
    total = {}
    for r in baseline:
        for link, value in flows(r.result).items():
            total[link] = total.get(link, 0) + value
    assert total == {
        "A|M|0": 11,
        "B|X|0": 5,
        "M|X|0": 3,
        "M|Y|0": 8,
        "X|t|0": 8,
        "Y|t|0": 8,
    }
    (installed,) = fitted.outputs.forwarding
    assert isinstance(installed, Forwarding)
    delivery = installed._run(
        cases=(failure,), workers=1, outputs=replace(options, forwarding=False)
    )
    stale = placement_readings(prep, "d", delivery).rows
    assert {r.id: r.result.delivered for r in stale} == {"a|0": 3, "b|0": 5}
    a_stale = next(r for r in stale if r.id == "a|0").result
    assert flows(a_stale) == {"A|M|0": 11, "M|X|0": 3, "X|t|0": 3}
    assert int(delivery.edge_drops[0, 0]) == 8


@pytest.mark.parametrize(
    "volume,extra,q,expected",
    [
        (4, 1, 1 / 8, {"A": (2, 2), "B": (3, 3)}),
        (0.25, 0.125, 1, {"A": (Fraction(1, 8), 1), "B": (Fraction(1, 4), 2)}),
    ],
)
def test_multi_leaf_declaration_source_weights_use_each_continuous_share(
    volume, extra, q, expected
):
    prep = merge_at_m(
        demand("^(A|B|t)$", "^t$", volume, id="matrix", mode="pairwise"),
        demand("^B$", "^t$", extra, id="extra", priority=1),
        q=q,
    )
    assert source_weights(prep) == expected
    ds = prep.rosters["d"]
    assert [
        (d.id, d.endpoints.sources, d.endpoints.destinations) for d in ds._demands
    ] == [
        ("matrix|0", ("A",), ("t",)),
        ("matrix|1", ("B",), ("t",)),
        ("extra|0", ("B",), ("t",)),
    ]
    assert ds.accounting[0].discards == ()
    assert (
        ds.accounting[0].declared
        == ds.accounting[0].resolved
        == (32 if q == 1 / 8 else 1)
    )
