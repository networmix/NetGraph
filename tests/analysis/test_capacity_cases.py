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
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand, PinnedDAG
from tests.forwarding_inputs import OPTIMIZED, declared
from tests.prepared import prepare, prepare_network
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


def state(result, index=0):
    return result.cases[index].states["converged"]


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
    query = CapacityQuery((AB, BA), OPTIMIZED)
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
    assert result.cases == (
        reduced,
        Case(),
        Case(capacities={1: 4, 0: 1}),
        Case(capacities={1: 0}),
        Case(capacities={1: 10}),
    )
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
            CapacityQuery((AB,), OPTIMIZED).run(
                base, cases=(Case(capacities={0: 1}), Case(capacities=capacities))
            )
        assert failure.value.path == ("cases", 1, *tail)
    assert CapacityQuery((AB,), OPTIMIZED).run(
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
        CapacityQuery((AB,), OPTIMIZED).run(base, cases=(Case(capacities={0: over}),))
    assert error.value.reason == ("capacity exceeds the prepared link capacity")
    large = indexed((2**61 - 1,))
    assert CapacityQuery((AB,), OPTIMIZED).run(
        large, cases=(Case(capacities={0: np.int64(2**61 - 2)}),)
    ).delivered.tolist() == [[2**61 - 2]]


def test_fixed_quantum_single_wire_cut_and_exact_export():
    q = 2.0**-10
    base = indexed((Fraction(31104, 3125),), q=q)
    loss = Fraction(23328, 3125)
    result = CapacityQuery((AB,), OPTIMIZED).run(
        base,
        cases=(Case(), Case(capacities={0: loss})),
        outputs=CAPACITY_OUTPUTS,
    )
    assert result.delivered.tolist() == [[10192], [7644]]
    assert result.outputs.min_cut[1, 0] == (DirectedLink(0, 0),)
    assert result.outputs.edge_flows.links[1, 0, 0, 0] == 7644
    assert result.cases[1].capacities == {0: loss}


def test_masked_pool_direction_uses_effective_capacity_for_ingress():
    preset = t3api.Mesh(
        "te-16", 16, t3api.CentralizedTE("optimized", prefer_headroom=True)
    )
    shared = Flow((0, 2), (1,))
    query = CapacityQuery(
        (shared,), forwarding=declared(preset), offer=32, design_demand=32
    )
    for disabled, mask in (
        ([False, True], Case()),
        ([False, False], Case(links=(1,))),
        ([False, False], Case(edges=(DirectedLink(1, 0),))),
    ):
        network = Network(("A", "B", "spare"), (0, 0), (1, 1), (32, 160), (1, 1))
        base = prepare_network(
            network,
            excluded_links=tuple(i for i, down in enumerate(disabled) if down),
            queries=(query,),
        )
        result = query.run(
            base,
            cases=(mask, replace(mask, capacities={1: 64})),
            workers=1,
            outputs=CAPACITY_OUTPUTS,
        )
        assert result.delivered.tolist() == [[32], [32]]
        assert result.ingress == (
            t3api.SyntheticIngress(0, 0),
            t3api.SyntheticIngress(0, 2),
        )
        assert result.outputs.residual.ingress is None
        # The retained installed graph keeps each case's own ingress capacity.
        installed = query.run(
            base,
            cases=(mask, replace(mask, capacities={1: 64})),
            workers=1,
            outputs=Outputs(forwarding=True, residual=True),
        ).outputs.forwarding
        assert [
            f._pairs[0].row._topology.graph.edge_capacity_units()[
                f._pairs[0].row._topology._edge_id_by_ref[result.ingress[0]]
            ]
            for f in installed
        ] == [193, 97]
    reverse = CapacityQuery((AB, BA), OPTIMIZED)
    assert reverse.run(
        base, cases=(replace(mask, capacities={1: 64}),)
    ).delivered.tolist() == [[32, 96]]


def test_declared_pinned_and_support_rebind_on_reduced_capacity():
    base = indexed()
    refs = {"only": (t3api.DirectedLink(1, 0),)}
    fixed = t3api.ForwardingModel(PinnedDAG("only"), supports=refs)
    support = t3api.ForwardingModel(
        t3api.CentralizedTE("optimized", support="only"), supports=refs
    )
    changed = Case(capacities={1: 4})
    for model in (fixed, support):
        q = CapacityQuery((AB,), model, offer=8)
        answer = q.run(
            base,
            cases=(Case(), changed),
            outputs=CAPACITY_OUTPUTS,
        )
        assert answer.delivered.tolist() == [[8], [4]]
        assert answer.outputs.edge_flows.links[1, 0, 1, 0] == 4
    base = prepare(
        base.network,
        units=UnitsSettings(base.q),
        demands={"late": (Demand("p", 8, AB, fixed),)},
    )
    roster = base.rosters["late"]
    result = PlacementQuery(roster.name).run(base, cases=(changed,))
    assert result.delivered.tolist() == [[4]]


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
    base = indexed(
        demands={
            "d": (
                Demand(
                    "d",
                    12,
                    Flow((0,), (1,)),
                    forwarding=t3api.ForwardingModel(t3api.CentralizedTE("optimized")),
                ),
            )
        }
    )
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


def test_positive_subunit_case_capacity_is_refused_and_exact_zero_is_allowed():
    net = Network(("x", "y", "z"), (0, 0, 2), (1, 2, 1), (10, 100, 100), (1, 1, 1))
    fixed = t3api_prepare(net, units=UnitsSettings(1))
    query = CapacityQuery((AB,), t3api.ForwardingModel(t3api.ShortestPaths()), offer=5)
    reduced = Case(capacities={DirectedLink(0, 0): Fraction(9, 10)})
    zero = Case(capacities={0: 0})
    with pytest.raises(InputError, match="below one unit of the quantum 1") as refused:
        query.run(fixed, cases=(Case(), reduced), workers=1)
    assert refused.value.path == ("cases", 1, "capacities", 0, 0)
    assert refused.value.value == Fraction(9, 10)
    assert query.run(fixed, cases=(Case(), zero), workers=1).delivered.tolist() == [
        [5],
        [5],
    ]

    auto = t3api_prepare(net)
    assert auto.q == Fraction(1, 512)
    # 0.9 * 512 = 460.8, while an exact zero still excludes the direct path.
    assert query.run(
        auto, cases=(Case(), reduced, zero), workers=1
    ).delivered.tolist() == [[2560], [460], [2560]]
    too_small = Case(capacities={0: Fraction(1, 1024)})
    with pytest.raises(InputError, match="below one unit of the quantum 1/512"):
        query.run(auto, cases=(too_small,), workers=1)
