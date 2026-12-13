"""Explicit failure cases preserve native cut values and resolved demand identities."""

import netgraph_core as ngc
import pytest

import ngraph as t3api
from ngraph import Case, Flow
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model.demand import Demand, Split
from tests.forwarding_inputs import OPTIMIZED
from tests.placement_fixture import network_of
from tests.prepared import prepare


def _network():
    return network_of((("A", "B", 10, 1), ("B", "C", 10, 1), ("A", "C", 5, 1)))


HEALTHY = (Case(),)
CASES = (*HEALTHY, *(Case(links=(j,)) for j in range(3)))


def _prepare(network=None, specs=()):
    return prepare(
        _network() if network is None else network,
        demands={"load": specs},
        units=UnitsSettings(1),
    )


def _capacity(prepared, cases=HEALTHY, *, workers=1):
    return CapacityQuery((Flow((0,), (2,)),), OPTIMIZED).run(
        prepared, cases=cases, workers=workers
    )


class TestFailureCapacity:
    def test_no_failure_policy_runs_one_baseline(self):
        value = _capacity(_prepare())
        assert len(value.cases) == 1
        assert value.delivered[0, 0] == 15

    @pytest.mark.parametrize("workers", [1, 2])
    def test_explicit_capacity_under_each_single_link_failure(self, workers):
        value = _capacity(_prepare(), CASES, workers=workers)
        assert value.workers == workers
        assert value.cases == CASES
        assert value.delivered[:, 0].tolist() == [15, 5, 10, 5]

    def test_both_links_down_delivers_zero(self):
        value = _capacity(_prepare(), (Case(), Case(links=(0, 1))))
        assert value.delivered[1, 0] == 0

    def test_pairwise_fabric_with_two_failures(self):
        from itertools import combinations

        network = network_of(
            [(f"spine{s}", f"leaf{leaf}", 10, 1) for s in (1, 2) for leaf in (1, 2, 3)]
        )
        prepared = _prepare(network)
        cases = (Case(), *(Case(links=pair) for pair in combinations(range(6), 2)))
        query = CapacityQuery(
            tuple(Flow((s,), (t,)) for s in (3, 4) for t in (0, 1, 2)), OPTIMIZED
        )
        value = query.run(prepared, cases=cases, workers=2)
        assert value.rows == tuple(query.pairs)
        assert value.delivered[0].tolist() == [20] * 6
        names = network.node_names.tolist()
        for c, case in enumerate(value.cases[1:], 1):
            excluded = set(case.links)
            assert len(excluded) == 2
            for r, pair in enumerate(value.rows):
                (source,), (target,) = pair.sources, pair.destinations
                # Enumerate all cuts of the five-node physical graph independently.
                cut_values = []
                for mask in range(1 << len(names)):
                    side = {i for i in range(len(names)) if mask & (1 << i)}
                    if source in side and target not in side:
                        cut_values.append(
                            sum(
                                c
                                for i, (s, t, c) in enumerate(
                                    zip(
                                        network.link_source,
                                        network.link_target,
                                        network.link_capacity[:, 0],
                                        strict=True,
                                    )
                                )
                                if i not in excluded and ((s in side) != (t in side))
                            )
                        )
                assert value.delivered[c, r] == min(cut_values)

    @pytest.mark.parametrize("workers", [1, 2])
    def test_native_failure_propagates_without_partial_result_and_retry(
        self, monkeypatch, workers
    ):
        prepared = _prepare()
        original = ngc.evaluate_demand

        def fail(*args, **kwargs):
            raise MemoryError("native result boundary")

        with monkeypatch.context() as patch:
            patch.setattr(ngc, "evaluate_demand", fail)
            with pytest.raises(MemoryError, match="native result boundary"):
                _capacity(prepared, CASES, workers=workers)
        assert ngc.evaluate_demand is original
        assert _capacity(prepared, CASES, workers=workers).delivered[0, 0] == 15


class TestDemandIdentities:
    def test_leaf_identity_under_failures(self):
        prepared = _prepare(
            specs=(
                Demand(
                    "load|0",
                    5,
                    Flow((0,), (2,)),
                    forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
                ),
            )
        )
        value = PlacementQuery("load").run(prepared, cases=CASES, workers=2)
        assert value.delivered[0].tolist() == [5]
        assert value.cases == CASES
        assert [(row.demand, row.branch) for row in value.rows] == [("load|0", ())]

    def test_grouped_shares_under_failures(self):
        network = network_of(
            [(name, "hub", 10, 1) for name in ("dc1/a", "dc1/b", "dc2/a", "dc2/b")]
        )
        spec = Demand(
            "load|0",
            4,
            Split((Flow((0, 1), (4,)), Flow((2, 3), (4,)))),
            forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
        )
        value = PlacementQuery("load").run(
            _prepare(network, (spec,)), cases=CASES, workers=1
        )
        assert len(value.rows) == 2
        assert value.reference.tolist() == [2, 2]
        assert value.delivered[0].tolist() == [2, 2]

    def test_prepared_placement_reuses_ids(self):
        prepared = _prepare(
            specs=(
                Demand(
                    "load|0",
                    5,
                    Flow((0,), (2,)),
                    forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
                ),
            )
        )
        for _ in range(2):
            result = PlacementQuery("load").run(prepared, workers=1)
            assert (
                result.delivered.tolist() == [[5]] and result.rows[0].demand == "load|0"
            )

    def test_unresolved_inputs_are_refused(self):
        spec = Demand(
            "load|0",
            5,
            Flow((0,), (2,)),
            forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
        )
        with pytest.raises(TypeError, match="expected text"):
            PlacementQuery((spec,))
        prepared = _prepare(specs=(spec,))
        assert PlacementQuery("load").run(prepared, workers=1).delivered.tolist() == [
            [5]
        ]
