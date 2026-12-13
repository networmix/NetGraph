"""Physical expansion and exact candidate selection, independent expected bounds."""

import pytest

import ngraph as t3api
from ngraph import DirectedLink, Flow, ForwardingModel, ShortestPaths
from ngraph.analysis.demands import scaled_expansion
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model.demand import Demand, Split
from tests.forwarding_inputs import declared
from tests.placement_fixture import network_of
from tests.prepared import prepare


def line():
    return network_of((("s", "t", 1, 3),))


def spec(volume=0.25, *, name="load"):
    return Demand(
        f"{name}|0",
        volume,
        Flow((0,), (1,)),
        forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
    )


def test_scale_uses_physical_total_not_nominal_units():
    result = prepare(line(), demands={"load": (spec(),)}, units=UnitsSettings(1))
    demands = result.rosters["load"]
    assert len(demands._demands) == 1
    assert demands._demands[0].nominal_units == 1
    assert demands._expansion_template[0].physical_volume == 0.25
    assert not result.units_report.target_met
    amounts, accounting = scaled_expansion(demands, 5, 1)
    assert dict(amounts) == {"load|0|0": 2}
    assert accounting[0].declared == accounting[0].resolved == 2
    assert accounting[0].discarded == 0
    assert (
        prepare(
            result.network, units=UnitsSettings(result.q), demands={"late": (spec(),)}
        )
        .rosters["late"]
        ._demands[0]
        .id
        == "load|0|0"
    )


def test_nested_expansion_uses_one_parent_round_then_declared_rr():
    network = network_of(tuple((f"s{i}", "t", 100, 1) for i in range(4)))
    root = Split(
        (Flow((0,), (4,)), Split(tuple(Flow((i,), (4,)) for i in range(1, 4))))
    )
    result = prepare(
        network,
        demands={
            "nested": (
                Demand(
                    "nested|0",
                    10,
                    root,
                    forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
                ),
            )
        },
        units=UnitsSettings(1),
    )
    resolved = result.rosters
    assert [d.nominal_units for d in resolved["nested"]._demands] == [5, 2, 2, 1]
    assert [d.id for d in resolved["nested"]._demands] == [
        f"nested|0|{i}" for i in range(4)
    ]
    assert resolved["nested"].accounting[0].declared == 10


def test_ids_are_local_to_each_roster():
    network = line()
    first, second = spec(name="a"), spec(1, name="a")
    resolved = prepare(
        network, demands={"a": (first,), "b": (second,)}, units=UnitsSettings(1)
    ).rosters
    assert resolved["a"].leaves[0].demand == resolved["b"].leaves[0].demand
    assert resolved["a"].leaves[0].rate != resolved["b"].leaves[0].rate


def test_zero_parent_counts_but_does_not_constrain_auto_resolution():
    result = prepare(line(), demands={"load": (spec(0),)})
    # Zero volume remains an in-scope leaf: floor3 gives q<=.001/3.
    assert result._topology.q == 2**-12
    assert result.units_report.input_bound.path == ("network", "link_capacity", 0)
    assert result.rosters["load"]._demands[0].nominal_units == 0


@pytest.mark.parametrize("zero_link", [("s", "a"), ("a", "t")])
def test_explicit_positive_weight_on_zero_capacity_prunes_the_dead_branch(zero_link):
    links = (("s", "a"), ("a", "t"), ("s", "b"), ("b", "t"))
    network = network_of(
        tuple((s, t, 0 if (s, t) == zero_link else 5, 1) for s, t in links)
    )
    weights = tuple(
        ((DirectedLink(i, int(network.link_source[i])), 1) for i in range(len(links)))
    )
    model = ForwardingModel(
        ShortestPaths(allocation="weighted", edge_weights="configured"),
        weights={"configured": weights},
    )
    demands = (Demand("load|0", 10, Flow((2,), (3,)), forwarding=declared(model)),)
    result = prepare(network, demands={"load": demands}, units=UnitsSettings(1))
    resolved = result.rosters
    assert resolved["load"]._demands[0].config.routing.edge_weights is not None


def test_totals_above_2_53_are_summed_in_exact_units_not_physical_floats():
    # At q = 1/2, volumes 2^52 and 0.5 are 2^53 and 1 units: the exact total is 2^53 + 1.
    # Summed as physical floats first, 2^52 + 0.5 is a binary64 tie that rounds to even
    # (2^52), which quantizes to 2^53.
    network = network_of((("A", "T", 1, 1), ("B", "T", 1, 1)))
    demands = (
        Demand(
            "a",
            2**52,
            Flow((0,), (2,)),
            forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
        ),
        Demand(
            "b",
            0.5,
            Flow((1,), (2,)),
            forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
        ),
    )
    prep = prepare(network, demands={"d": demands}, units=UnitsSettings(0.5))
    accounting = prep.rosters["d"].accounting
    assert [a.declared for a in accounting] == [2**53, 1]
    result = PlacementQuery("d").run(prep, workers=1)
    assert result.reference.tolist() == [2**53, 1]
    assert sum(map(int, result.reference)) == 2**53 + 1
    assert [leaf.declared for leaf in result.accounting] == [2**53, 1]
