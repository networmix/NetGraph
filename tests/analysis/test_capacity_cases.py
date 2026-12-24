"""Fixed-quantum capacity cases preserve identities and rebuild forwarding."""

from dataclasses import replace
from fractions import Fraction
from pickle import dumps, loads
from weakref import ref

import netgraph_core as ngc
import numpy as np
import pytest

import ngraph as t3api
from ngraph import Case, DirectedLink, Flow, InputError, InputTypeError, Outputs
from ngraph.analysis import cases as case_module
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import OPTIMIZED
from tests.prepared import MaxFlow, prepare_network
from tests.prepared import prepare as t3api_prepare

AB, BA = Flow((0,), (1,)), Flow((1,), (0,))
OUTPUTS = ngc.OutputOptions(
    edge_flows=True,
    residual=True,
    edge_reservations=True,
    min_cut=True,
    saturated_boundary_edges=True,
    program=True,
    by_source=True,
)

CAPACITY_OUTPUTS = Outputs(
    edge_flows=True,
    residual=True,
    edge_reservations=True,
    min_cut=True,
    saturated_boundary_edges=True,
    by_source=True,
)


def indexed(amounts=(2, 10), *, disabled=None, q=1, repair=None, **fields):
    size = len(amounts)
    network = Network(
        ("A", "B"),
        [0] * size,
        [1] * size,
        amounts,
        [1] * size,
        node_local_repair=repair,
    )
    return prepare_network(
        network,
        q,
        excluded_links=tuple(i for i, down in enumerate(disabled or ()) if down),
        **fields,
    )


def test_reuses_effective_sets_with_stable_edges_and_input_order(monkeypatch):
    base = indexed()
    requested = {0: 1, 1: 4}
    reduced = Case(capacities=requested)
    requested.clear()
    assert loads(dumps(reduced)) == reduced
    with pytest.raises(TypeError, match="immutable"):
        reduced.capacities[1] = 8

    seen = []
    graphs = []
    build = case_module._case_topology

    def track(topology, changes, metrics=()):
        assert all(graph() is None for graph in graphs)
        variant = build(topology, changes, metrics)
        assert topology is base._topology
        assert variant.q == topology.q
        np.testing.assert_array_equal(
            variant.graph.input_positions(), topology.graph.input_positions()
        )
        seen.append((variant.graph.uid(), changes))
        graphs.append(ref(variant.graph))
        return variant

    monkeypatch.setattr(case_module, "_case_topology", track)
    query = MaxFlow((AB, BA))
    result = query.run(
        base,
        cases=(
            reduced,
            Case(),
            Case(capacities={1: 4, 0: 1}),
            Case(capacities={1: 0}),
            Case(capacities={1: 10}),
        ),
        workers=2,
        outputs=CAPACITY_OUTPUTS,
    )
    assert result.delivered.tolist() == [[5, 5], [12, 12], [5, 5], [2, 2], [12, 12]]
    assert len({uid for uid, _ in seen}) == len(seen) == 2
    assert all(graph() is None for graph in graphs)


@pytest.mark.parametrize(
    ("capacities", "tail", "error_type", "reason"),
    [
        ([], ("capacities",), InputTypeError, "expected a mapping"),
        ({True: 1}, ("capacities",), InputTypeError, "a case names physical elements"),
        (
            {0: False},
            ("capacities", 0),
            InputTypeError,
            "expected a finite real number",
        ),
        ({2: 1}, ("capacities", 2), InputError, "unknown link"),
        ({-1: 0}, ("capacities", -1), InputError, "unknown link"),
        (
            {1: -1},
            ("capacities", 1),
            InputError,
            "expected a finite nonnegative amount",
        ),
        (
            {1: float("inf")},
            ("capacities", 1),
            InputError,
            "expected a finite nonnegative amount",
        ),
        (
            {1: float("nan")},
            ("capacities", 1),
            InputError,
            "expected a finite nonnegative amount",
        ),
        ({1: Fraction(1001, 100)}, ("capacities", 1), InputError, "capacity exceeds"),
    ],
)
def test_invalid_amount_is_located_before_building_variants(
    capacities, tail, error_type, reason, monkeypatch
):
    base = indexed()

    def unexpected(*_):
        raise AssertionError("built a variant before checking the batch")

    with monkeypatch.context() as patch:
        patch.setattr(case_module, "_case_topology", unexpected)
        with pytest.raises(error_type, match=reason) as failure:
            MaxFlow((AB,)).run(
                base, cases=(Case(capacities={0: 1}), Case(capacities=capacities))
            )
        assert failure.value.path == ("cases", 1, *tail)
    assert MaxFlow((AB,)).run(
        base, cases=(Case(capacities={0: 1}),)
    ).delivered.tolist() == [[11]]


@pytest.mark.parametrize("requested", ("stale", "repair"))
def test_named_states_retire_and_masked_capacity_is_ignored(requested):
    base = indexed(
        repair=(False, False),
        demands={
            "d": (
                Demand(
                    "d",
                    3,
                    Flow((0,), (1,)),
                    forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
                ),
            )
        },
    )
    with pytest.raises(TypeError, match="unexpected keyword argument 'states'"):
        PlacementQuery("d", states=(requested,))
    result = PlacementQuery("d").run(base, outputs=t3api.Outputs(forwarding=True))
    kept = result.outputs.forwarding[0]._run(
        cases=(Case(links=(1,), capacities={1: 5}),)
    )
    assert kept.delivered.tolist() == [[2]]


def test_exact_capacity_limit_at_auto_resolution_and_near_native_bound():
    amount = Fraction(149, 100)
    base = indexed((amount,), q="auto")
    from ngraph.analysis.units import capacity_units

    q = base._topology.q
    over = amount + Fraction(q) / 1024
    assert capacity_units(amount, q, ("capacity",)) == capacity_units(
        over, q, ("capacity",)
    )
    with pytest.raises(InputError) as error:
        MaxFlow((AB,)).run(base, cases=(Case(capacities={0: over}),))
    assert error.value.reason == ("capacity exceeds the prepared link capacity")
    large = indexed((2**61 - 1,))
    assert MaxFlow((AB,)).run(
        large, cases=(Case(capacities={0: np.int64(2**61 - 2)}),)
    ).delivered.tolist() == [[2**61 - 2]]


def test_fixed_quantum_single_wire_cut_and_exact_export():
    q = 2.0**-10
    base = indexed((Fraction(31104, 3125),), q=q)
    loss = Fraction(23328, 3125)
    result = MaxFlow((AB,)).run(
        base,
        cases=(Case(), Case(capacities={0: loss})),
        outputs=CAPACITY_OUTPUTS,
    )
    assert result.delivered.tolist() == [[10192], [7644]]
    assert result.edges("min_cut")[1, 0] == (DirectedLink(0, 0),)
    assert result.links("edge_flows")[1, 0, 0, 0] == 7644


def test_case_capacity_and_closed_links_join_in_each_direction():
    for disabled, mask in (
        ([False, True], Case()),
        ([False, False], Case(links=(1,))),
        ([False, False], Case(edges=(DirectedLink(1, 0),))),
    ):
        network = Network(("A", "B"), (0, 0), (1, 1), (32, 160), (1, 1))
        base = prepare_network(
            network, excluded_links=tuple(i for i, down in enumerate(disabled) if down)
        )
        result = MaxFlow((AB, BA)).run(base, cases=(replace(mask, capacities={1: 64}),))
        # A link closed from one end keeps its reduced capacity from the other.
        assert result.delivered.tolist() == [[32, 96 if mask.edges else 32]]


@pytest.mark.parametrize("workers", (1, 2))
def test_full_capacity_sensitive_rows_match_fixed_quantum_repreparation(workers):
    def build(amounts):
        net = Network(("A", "B"), (0, 0), (1, 1), amounts, (1, 1))
        row = Demand(
            "d",
            16,
            Flow((0,), (1,)),
            t3api.ForwardingModel(t3api.ShortestPaths(allocation="weighted")),
        )
        return t3api_prepare(net, demands={"d": (row,)}, units=UnitsSettings(1))

    base, reduced = build((10, 10)), build((6, 10))
    query = PlacementQuery("d")
    flags = t3api.Outputs(
        edge_flows=True,
        residual=True,
        edge_reservations=True,
        min_cut=True,
        saturated_boundary_edges=True,
        cost=True,
        by_source=True,
    )
    changed = Case(capacities={0: 6})
    answer = query.run(
        base, cases=(Case(), changed, changed), outputs=flags, workers=workers
    )
    expected = query.run(reduced, outputs=flags, workers=workers)
    for index in (1, 2):
        np.testing.assert_array_equal(answer.delivered[index], expected.delivered[0])
        assert answer.outputs.cost[index, 0] == expected.outputs.cost[0, 0]
        assert answer.outputs.min_cut[index, 0] == expected.outputs.min_cut[0, 0]
        assert (
            answer.outputs.saturated_boundary_edges[index, 0]
            == expected.outputs.saturated_boundary_edges[0, 0]
        )
        for field in ("edge_flows", "residual", "edge_reservations"):
            np.testing.assert_array_equal(
                getattr(answer.outputs, field).links[index],
                getattr(expected.outputs, field).links[0],
            )
    assert answer.outputs.edge_flows.links[0, 0, :, 0].tolist() == [8, 8]
    assert answer.outputs.edge_flows.links[1, 0, :, 0].tolist() == [6, 10]


def test_failure_in_second_variant_can_retry_original_preparation(monkeypatch):
    base = indexed(demands={"d": (Demand("d", 12, Flow((0,), (1,)), OPTIMIZED),)})
    query = PlacementQuery("d")
    cases = (Case(capacities={0: 1}), Case(capacities={0: 1}), Case(capacities={1: 4}))
    rebuild = case_module._case_topology
    calls = []

    def interrupted(topology, changes, metrics=()):
        calls.append(changes)
        if len(calls) == 2:
            raise MemoryError("variant allocation")
        return rebuild(topology, changes, metrics)

    with monkeypatch.context() as patch:
        patch.setattr(case_module, "_case_topology", interrupted)
        with pytest.raises(MemoryError, match="variant allocation"):
            query.run(base, cases=cases, workers=2)
    assert len(calls) == 2
    assert query.run(base, cases=cases, workers=2).delivered.tolist() == [
        [11],
        [11],
        [6],
    ]
    assert query.run(base).delivered.tolist() == [[12]]
