"""Whole-declaration exclusions retain their own reason and never own traffic pools."""

from dataclasses import replace
from fractions import Fraction

import pytest
from netlab_model import PlacementTotals

import ngraph as t3api
from ngraph import Flow
from ngraph.analysis.demands import scaled_expansion
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand, Split, Unplaced
from ngraph.results import ExpansionLeaf
from tests.forwarding_inputs import declared
from tests.prepared import prepare, run_scale

TE = t3api.Mesh("te-16", 16, t3api.CentralizedTE("optimized", prefer_headroom=True))


def network():
    return Network(("A", "B", "C"), (0, 1), (1, 2), (100, 100), (1, 2))


def prepared_demands(*specs, network_=None, queries=()):
    return prepare(
        network() if network_ is None else network_,
        demands={"d": specs},
        queries=queries,
        units=UnitsSettings(1),
    )


@pytest.mark.parametrize("reason", ["self_pair", "filtered"])
def test_wholly_excluded_root_keeps_its_declared_reason(reason):
    prepared = prepared_demands(
        Demand(
            "d|0",
            11,
            Unplaced(reason),
            forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
        )
    )
    ds = prepared.rosters["d"]
    assert ds._demands == ()
    root = ds._expansion_template[0].root
    assert isinstance(root, ExpansionLeaf)
    assert (root.id, root.order, root.endpoints, root.discard_reason) == (
        "d|0|0",
        0,
        None,
        reason,
    )
    for alpha in (1, 4):
        amounts, (accounting,) = scaled_expansion(ds, alpha, 1)
        assert dict(amounts) == {}
        assert (
            accounting.demand,
            accounting.declared,
            accounting.resolved,
            accounting.discarded,
        ) == ("d|0", 11 * alpha, 0, 11 * alpha)
        assert [(s.branch, s.units, s.reason) for s in accounting.discards] == [
            ((), 11 * alpha, reason)
        ]
        placed = PlacementQuery(ds.name, scale=alpha).run(prepared, workers=1)
        assert placed.accounting == (accounting,)
        assert placed.rows == () and placed.delivered.shape == (1, 0)


@pytest.mark.parametrize("first_reason", ["self_pair", "filtered"])
def test_each_declaration_owns_its_exclusion_reason(first_reason):
    first = Demand(
        "d|0",
        4,
        Flow((0,), (1,)),
        forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
    )
    second_reason = "filtered" if first_reason == "self_pair" else "self_pair"
    second = Demand(
        "d|1",
        6,
        Unplaced(second_reason),
        forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
    )
    ds = prepared_demands(first, second).rosters["d"]
    assert [(d.id, d.base_id, d.nominal_units) for d in ds._demands] == [
        ("d|0|0", "d|0", 4)
    ]
    assert [
        (
            a.demand,
            a.declared,
            a.resolved,
            a.discarded,
            [(s.branch, s.units, s.reason) for s in a.discards],
        )
        for a in ds.accounting
    ] == [("d|0", 4, 4, 0, []), ("d|1", 6, 0, 6, [((), 6, second_reason)])]


@pytest.mark.parametrize("admission", ["controlled", "none"])
@pytest.mark.parametrize("excluded", ["self_pair", "filtered", "empty_selection"])
def test_wholly_excluded_pooled_declaration_owns_no_pool_or_budget(admission, excluded):
    dead = Demand(
        "dead",
        6,
        Unplaced(excluded),
        forwarding=replace(declared(TE), admission=admission),
    )
    live = Demand(
        "live",
        6,
        Flow((1, 3), (2,)),
        forwarding=replace(declared(TE), admission=admission),
    )
    physical = Network(("A", "B", "C", "spare"), (0, 1), (1, 2), (100, 100), (1, 2))
    placement_query = PlacementQuery("d")
    queries = (placement_query, MaxScaleQuery("d"))
    control = prepared_demands(live, network_=physical, queries=queries)
    augmented = prepared_demands(dead, live, network_=physical, queries=queries)
    assert tuple(augmented._topology.pool_heads) == ((0, None),)
    ds = augmented.rosters["d"]
    assert [(d.id, d.nominal_units, d.pool.physical_sources) for d in ds._demands] == [
        ("live|0", 6, ("B", "spare"))
    ]
    assert [(s.branch, s.units, s.reason) for s in ds.accounting[0].discards] == [
        ((), 6, excluded)
    ]
    before, after = (
        placement_query.run(p, workers=2, outputs=t3api.Outputs(edge_flows=True))
        for p in (control, augmented)
    )
    assert before.delivered.tolist() == after.delivered.tolist()
    assert (
        before.outputs.edge_flows.links.tolist()
        == after.outputs.edge_flows.links.tolist()
    )
    assert before.ingress == after.ingress
    assert after.reference.tolist() == [6]
    assert after.delivered.tolist() == [[6]]


@pytest.mark.parametrize(
    "kind",
    [
        "zero",
        "self_pair",
        "filtered",
        "empty_selection",
        "no_shared_labels",
        "empty_groups",
        "discarded_and_zero",
    ],
)
@pytest.mark.parametrize("retain", [False, True])
def test_max_scale_nothing_offered_is_one_probe_with_accounting(kind, retain):
    live_zero = Demand(
        "zero",
        0,
        Flow((1,), (2,)),
        forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
    )
    reason = (
        "filtered"
        if kind == "filtered"
        else "empty_selection"
        if kind in ("empty_selection", "no_shared_labels", "empty_groups")
        else "self_pair"
    )
    root = (
        Split((Unplaced(reason), Unplaced(reason)))
        if kind == "empty_groups"
        else Unplaced(reason)
    )
    dead = Demand(
        "dead", 6, root, forwarding=t3api.ForwardingModel(t3api.ShortestPaths())
    )
    specs = {"zero": (live_zero,), "discarded_and_zero": (dead, live_zero)}.get(
        kind, (dead,)
    )
    prepared = prepared_demands(*specs)
    ds = prepared.rosters["d"]
    (result,) = run_scale(
        MaxScaleQuery(ds.name),
        prepared,
        up_to=4,
        probe_results=retain,
    )
    assert (result.scale, result.best_probe, result.stop_reason) == (
        4,
        0,
        "up_to",
    )
    assert result.history == (
        t3api.MaxScaleProbe(
            0,
            Fraction(4),
            "feasible",
            PlacementTotals(0, 0, 0, 0, 0, 0, Fraction(1), True),
            None,
            None,
        ),
    )
    assert result.best.delivered.tolist() == (
        [[0]] if kind in ("zero", "discarded_and_zero") else [[]]
    )
    assert (dict(result.probes) if retain else result.probes) == (
        {0: result.best} if retain else None
    )
    expected = []
    for spec in specs:
        declared = int(spec.rate) * 4
        discards = (
            ()
            if spec.id == "zero"
            else (((0,), 12, reason), ((1,), 12, reason))
            if kind == "empty_groups"
            else (((), declared, reason),)
        )
        expected.append((spec.id, declared, 0, declared, discards))
    assert [
        (
            a.demand,
            a.declared,
            a.resolved,
            a.discarded,
            tuple((d.branch, d.units, d.reason) for d in a.discards),
        )
        for a in result.best.accounting
    ] == expected


def test_max_scale_tiny_and_unreachable_traffic_still_offer_traffic():
    cases = (
        (network(), (0,), (2,), 0.25),
        (Network(("A", "C"), (), (), (), ()), (1,), (0,), 6),
    )
    for net, source, target, volume in cases:
        prepared = prepared_demands(
            Demand(
                "d",
                volume,
                Flow(source, target),
                forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
            ),
            network_=net,
        )
        (result,) = run_scale(MaxScaleQuery("d"), prepared, up_to=4)
        assert result.stop_reason == ("up_to" if volume == 0.25 else "resolution")
        assert result.history[0].outcome == (
            "feasible" if volume == 0.25 else "infeasible"
        )
