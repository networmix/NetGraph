"""Named capacity questions on prepared physical topologies."""

import pytest

from ngraph import Case, Flow
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from tests.controller.helpers import physical_case
from tests.forwarding_inputs import OPTIMIZED
from tests.prepared import link_columns, prepare


def _network(nodes, links, **options):
    names = tuple(sorted(nodes))
    by_name = {label: index for index, label in enumerate(names)}
    return Network(
        names,
        *link_columns(
            [(by_name[a], by_name[b], value, 1) for a, b, value in sorted(links)]
        ),
        **options,
    )


def _prepared(network):
    return prepare(network, units=UnitsSettings(1))


def pair(prepared, source, target):
    by_name = prepared._topology.node_id_by_name
    return Flow((by_name[source],), (by_name[target],))


class TestMaxFlow:
    def test_max_flow_simple(self):
        prepared = _prepared(_network(("A", "B", "C"), (("A", "B", 5), ("B", "C", 3))))
        result = CapacityQuery((pair(prepared, "A", "C"),), OPTIMIZED).run(
            prepared, workers=1
        )
        (row,) = result.rows
        assert row == Flow((0,), (2,))
        assert result.delivered[0, 0] == 3

    def test_max_flow_multi_parallel(self):
        prepared = _prepared(
            _network(
                ("A", "B", "C", "D"),
                (("A", "B", 5), ("B", "C", 5), ("A", "D", 5), ("D", "C", 5)),
            )
        )
        result = CapacityQuery((pair(prepared, "A", "C"),), OPTIMIZED).run(
            prepared, workers=1
        )
        assert result.delivered[0, 0] == 10

    def test_max_flow_no_source(self):
        prepared = _prepared(_network(("B", "C"), (("B", "C", 10),)))
        with pytest.raises(ValueError, match="nonempty distinct"):
            CapacityQuery((Flow(*((), (1,))),), OPTIMIZED)
        assert (
            CapacityQuery((pair(prepared, "B", "C"),), OPTIMIZED)
            .run(prepared, workers=1)
            .delivered[0, 0]
            == 10
        )

    def test_max_flow_no_sink(self):
        prepared = _prepared(_network(("A", "B"), (("A", "B", 10),)))
        with pytest.raises(ValueError, match="nonempty distinct"):
            CapacityQuery((Flow(*((0,), ())),), OPTIMIZED)
        assert (
            CapacityQuery((pair(prepared, "A", "B"),), OPTIMIZED)
            .run(prepared, workers=1)
            .delivered[0, 0]
            == 10
        )

    def test_max_flow_with_attribute_grouping_combine(self):
        network = _network(("S1", "S2", "T1"), (("S1", "T1", 5), ("S2", "T1", 3)))
        result = CapacityQuery((Flow((0, 1), (2,)),), OPTIMIZED).run(
            _prepared(network), workers=1
        )
        (row,) = result.rows
        assert row == Flow((0, 1), (2,))
        assert result.delivered[0, 0] == 8

    def test_max_flow_with_mixed_attr_and_regex(self):
        network = _network(("S1", "S2", "T1", "T2"), (("S1", "T1", 2), ("S2", "T2", 3)))
        result = CapacityQuery((Flow((0, 1), (2,)), Flow((0, 1), (3,))), OPTIMIZED).run(
            _prepared(network), workers=1
        )
        assert result.rows == (Flow((0, 1), (2,)), Flow((0, 1), (3,)))
        assert result.delivered.tolist() == [[2, 3]]

    def test_max_flow_overlap_detection_coverage(self):
        prepared = _prepared(_network(("A", "B", "C"), (("A", "B", 5), ("B", "C", 3))))
        with pytest.raises(ValueError, match="disjoint or one node"):
            CapacityQuery((Flow((0, 1), (1, 2)),), OPTIMIZED)
        assert (
            CapacityQuery((pair(prepared, "A", "C"),), OPTIMIZED)
            .run(prepared, workers=1)
            .delivered[0, 0]
            == 3
        )

    def test_max_flow_disabled_nodes_coverage(self):
        nodes = ("A", "B", "C")
        links = (("A", "B", 10), ("B", "C", 10))
        query = CapacityQuery((Flow((0,), (2,)),), OPTIMIZED)
        result = CapacityQuery(query.pairs, OPTIMIZED).run(
            _prepared(_network(nodes, links)), cases=(Case(nodes=(0,)),)
        )
        assert result.delivered[0, 0] == 0
        control = query.run(_prepared(_network(nodes, links)))
        assert control.delivered[0, 0] == 10

    def test_max_flow_disabled_link_coverage(self):
        network = _network(
            ("A", "B", "C"),
            (("A", "B", 10), ("B", "C", 10)),
        )
        result = CapacityQuery((Flow((0,), (2,)),), OPTIMIZED).run(
            _prepared(network), cases=(Case(links=(0,)),)
        )
        assert result.delivered[0, 0] == 0


class TestMaxFlowPairwise:
    def test_pairwise_mode_basic(self):
        prepared = _prepared(
            _network(("S1", "S2", "T1", "T2"), (("S1", "T1", 5), ("S2", "T2", 3)))
        )
        result = CapacityQuery(
            tuple(pair(prepared, s, t) for s in ("S1", "S2") for t in ("T1", "T2")),
            OPTIMIZED,
        ).run(prepared, workers=2)
        assert result.rows == tuple(
            pair(prepared, s, t) for s in ("S1", "S2") for t in ("T1", "T2")
        )
        assert result.delivered.tolist() == [[5, 0, 0, 3]]

    def test_pairwise_with_shared_intermediate(self):
        prepared = _prepared(
            _network(
                ("S1", "S2", "X", "T1", "T2"),
                (("S1", "X", 10), ("S2", "X", 10), ("X", "T1", 5), ("X", "T2", 5)),
            )
        )
        result = CapacityQuery(
            tuple(pair(prepared, s, t) for s in ("S1", "S2") for t in ("T1", "T2")),
            OPTIMIZED,
        ).run(prepared, workers=2)
        assert len(result.rows) == 4 and result.delivered.tolist() == [[5] * 4]


class TestMaxFlowCombine:
    def test_combine_mode_aggregates(self):
        prepared = _prepared(
            _network(
                ("S1", "S2", "X", "T1", "T2"),
                (("S1", "X", 5), ("S2", "X", 5), ("X", "T1", 5), ("X", "T2", 5)),
            )
        )
        result = CapacityQuery((Flow((0, 1), (2, 3)),), OPTIMIZED).run(
            prepared, workers=1
        )
        assert result.rows == (Flow((0, 1), (2, 3)),)
        assert result.delivered.tolist() == [[10]]


class TestExclusions:
    @pytest.mark.parametrize("scope,path", [("node", "^B$"), ("link", r"^A\|B$")])
    def test_exclude_node_or_link(self, scope, path):
        prepared = _prepared(
            _network(
                ("A", "B", "C", "D"),
                (("A", "B", 5), ("B", "D", 5), ("A", "C", 3), ("C", "D", 3)),
            )
        )
        failure = (
            physical_case(prepared, nodes=("B",))
            if scope == "node"
            else physical_case(prepared, links=("A|B|0",))
        )
        result = CapacityQuery((pair(prepared, "A", "D"),), OPTIMIZED).run(
            prepared, cases=(Case(), failure), workers=2
        )
        assert result.delivered[:, 0].tolist() == [8, 3]


class TestPreparedRepeat:
    def test_repeated_cases(self):
        prepared = _prepared(
            _network(
                ("A", "B", "C", "D"),
                (("A", "B", 5), ("B", "D", 5), ("A", "C", 3), ("C", "D", 3)),
            )
        )
        query = CapacityQuery((pair(prepared, "A", "D"),), OPTIMIZED)
        assert query.run(prepared, workers=1).delivered[0, 0] == 8
        for name, expected in (("B", 3), ("C", 5)):
            failure = physical_case(prepared, nodes=(name,))
            result = CapacityQuery(query.pairs, OPTIMIZED).run(
                prepared, cases=(Case(), failure), workers=1
            )
            assert result.delivered[1, 0] == expected
        assert query.run(prepared, workers=1).delivered[0, 0] == 8
