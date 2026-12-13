"""Column ownership and physical identity at the native graph boundary."""

from fractions import Fraction

import numpy as np
import pytest
from netlab_model import ask, attach, build_model

from ngraph import InputError, Outputs, frontend
from ngraph.analysis.topology import _Ingress
from ngraph.model._typed_network import DirectedLink, Network, SyntheticIngress
from tests.frontend.readings import loads_by_end
from tests.prepared import (
    link_columns,
    native_topology,
    physical_statistics,
    prepare_request,
)


def test_columns_own_inputs_and_keep_two_edge_ids_per_link():
    inputs = (
        np.array(["Z", "A", "isolated"]),
        np.array([1, 1, 1]),
        np.array([0, 0, 2]),
        np.array([2, 10, 5]),
        np.array([1, 1, 3]),
    )
    network = Network(*inputs)
    before = native_topology(network, 1)
    for original, column in zip(
        inputs,
        (
            network.node_names,
            network.link_source,
            network.link_target,
            network.link_capacity,
            network.link_metric,
        ),
        strict=True,
    ):
        assert not np.shares_memory(column, original)
        with pytest.raises(ValueError, match="WRITEABLE"):
            column.setflags(write=True)
        with pytest.raises(ValueError, match="read-only"):
            column.flat[0] = original[0]
        original[:] = original[0]
    inputs[0][:] = "X"
    topology = native_topology(network, 1, (_Ingress(0, (0, 1), 13),))
    graph = topology.graph
    assert topology.node_names == ("A", "Z", "isolated")
    assert topology._public_names == ("Z", "A", "isolated")
    assert topology.link_edges.shape == (3, 2)
    assert topology.link_edges.dtype == np.int64
    with pytest.raises(ValueError, match="WRITEABLE"):
        topology.link_edges.setflags(write=True)
    assert len(set(topology.link_edges.ravel())) == 6
    allowed = topology.disabled.edge_allowed()
    for i, (a, b, capacity, cost) in enumerate(
        ((1, 0, 2, 1), (1, 0, 10, 1), (1, 2, 5, 3))
    ):
        forward, reverse = topology.link_edges[i]
        assert topology.edge_refs[forward] == DirectedLink(i, a)
        assert topology.edge_refs[reverse] == DirectedLink(i, b)
        assert (graph.edge_sources()[forward], graph.edge_destinations()[forward]) == (
            topology._native_nodes[a],
            topology._native_nodes[b],
        )
        assert (graph.edge_sources()[reverse], graph.edge_destinations()[reverse]) == (
            topology._native_nodes[b],
            topology._native_nodes[a],
        )
        assert graph.edge_capacity_units()[[forward, reverse]].tolist() == [
            capacity,
            capacity,
        ]
        assert graph.edge_costs()[[forward, reverse]].tolist() == [cost, cost]
        assert allowed[[forward, reverse]].tolist() == [True, True]
    np.testing.assert_array_equal(
        before.graph.edge_capacity_units()[before.link_edges],
        graph.edge_capacity_units()[topology.link_edges],
    )
    assert np.bincount(
        graph.edge_sources()[topology.link_edges.ravel()], minlength=3
    ).tolist() == [3, 2, 1]
    attachments = {
        ref.source: (
            int(graph.edge_capacity_units()[i]),
            int(graph.edge_sources()[i]),
            int(graph.edge_destinations()[i]),
            int(graph.edge_costs()[i]),
        )
        for i, ref in enumerate(topology.edge_refs)
        if isinstance(ref, SyntheticIngress) and ref.owner == 0
    }
    assert attachments == {0: (13, 3, 1, 1), 1: (18, 3, 0, 1)}


@pytest.mark.parametrize(
    ("position", "value", "field"),
    [
        (0, ["A", "A"], "node_names"),
        (1, [[0]], "link_source"),
        (1, [True], "link_source"),
        (1, [-1], "link_source"),
        (2, [], "link_target"),
        (2, np.array([2**64 - 1], dtype=np.uint64), "link_target"),
        (3, [-1], "link_capacity"),
        (3, [True], "link_capacity"),
        (3, np.array([np.inf]), "link_capacity"),
        (3, [float("nan")], "link_capacity"),
        (4, [0], "link_metric"),
        (4, [1.5], "link_metric"),
        (4, [2**62], "link_metric"),
        (5, [True, 0], "node_local_repair"),
        (6, [1], "node_switchover"),
    ],
)
def test_column_refusals(position, value, field):
    columns = [["A", "B"], [0], [1], [1], [1], [False, False], [False, None]]
    assert Network(*columns).link_metric.tolist() == [[1, 1]]
    columns[position] = value
    with pytest.raises(ValueError, match=rf"^{field}"):
        Network(*columns)


def test_columns_preserve_exact_amounts_and_empty_behavior():
    rows = [(0, 1, 2**53 + 1, 1), (0, 1, Fraction(31104, 3125), 3)]
    network = Network(["B", "A"], *link_columns(rows))
    whole = native_topology(network, 1)
    assert whole.graph.edge_capacity_units()[whole.link_edges].tolist() == [
        [2**53 + 1, 2**53 + 1],
        [9, 9],
    ]
    rational = Network(["A", "B"], *link_columns(rows[1:]))
    tiny = native_topology(rational, 2**-10)
    assert tiny.graph.edge_capacity_units()[tiny.link_edges].tolist() == [
        [10192, 10192]
    ]
    empty = native_topology(Network(["isolated"], *link_columns(iter(()))), 1)
    assert empty.node_names == ("isolated",)
    assert empty.link_edges.shape == (0, 2)
    assert empty.edge_refs == ()
    with pytest.raises(ValueError, match=r"link_capacity\[0\]"):
        Network(["A", "B"], (0,), (1,), (-1,), (1,))


@pytest.mark.parametrize(
    ("capacity", "cost", "field"), [(2**61, 1, "capacity"), (1, 2**61, "cost")]
)
@pytest.mark.parametrize("links", [1, 8])
def test_directed_aggregate_limit_is_checked_without_narrowing(
    capacity, cost, field, links
):
    with pytest.raises(ValueError, match=rf"augmented {field} sum"):
        native_topology(
            Network(["A", "B"], *link_columns([(0, 1, capacity, cost)] * links)), 1
        )


def test_frontend_parallels_and_index_order():
    doc = {
        "units": {"resolution": 1},
        "network": {
            "nodes": {"A": {}, "B": {}, "isolated": {}},
            "links": {
                "a-small": {"ends": ["A", "B"], "capacity": 2},
                "b-big": {"ends": ["A", "B"], "capacity": 10},
            },
        },
        "domains": {
            "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
        },
        "demands": {"d": {"source": "A", "destination": "B", "rate": 12}},
        "questions": {"q": {"type": "placement", "demands": "d"}},
    }
    for policy, delivered, loads in (
        ({"routing": "shortest_paths"}, 4, [2, 2]),
        ({"routing": "centralized_te"}, 12, [2, 10]),
    ):
        doc["domains"]["net"]["forwarding"] = policy
        model = build_model(doc)
        req = ask(model, "q")
        result = frontend.run(req, outputs=Outputs(loads=True))
        (study,) = attach(model, req, result).studies
        assert study.value("delivered", 0) == [delivered]
        assert loads_by_end(study, 0, [0, 1]) == (loads, [0, 0])
        assert result.native._prepared._topology.node_names == ("A", "B", "isolated")


def test_frontend_uses_typed_link_identity_for_native_ties():
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {"A": {}, "A{": {}, "A|": {}, "AB": {}, "T": {}},
                "links": {
                    **{
                        f"wire-{i:02}": {"ends": ["A", "T"], "capacity": 10}
                        for i in range(12)
                    },
                    "prefix": {"ends": ["AB", "T"], "capacity": 10},
                    "brace": {"ends": ["A{", "T"], "capacity": 10},
                    "bar": {"ends": ["A|", "T"], "capacity": 10},
                },
            },
            "domains": {
                "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
            },
            "demands": {"d": {"source": "A", "destination": "T", "rate": 3}},
            "questions": {
                "q": {
                    "type": "placement",
                    "demands": "d",
                }
            },
        }
    )
    req = ask(model, "q")
    prepared = prepare_request(req)
    topology = prepared._topology
    assert topology._link_label(prepared.units_report.split_bound.path[2]) == (
        "bar (A|, T)"
    )
    assert topology.node_names == ("A", "AB", "A{", "A|", "T")
    assert (
        topology.graph.edge_sources()[topology.link_edges[:, 0]].tolist()
        == [3, 2, 1] + [0] * 12  # bar (A|), brace (A{), prefix (AB), then wire-00..11
    )
    (study,) = attach(
        model, req, frontend.run(req, outputs=Outputs(loads=True))
    ).studies
    by_name = dict(
        zip(
            model.links.address(req.network.link_rows),
            req.network.link_rows,
            strict=True,
        )
    )
    rows = [int(by_name[f"wire-{i:02}"]) for i in range(12)]
    assert loads_by_end(study, 0, rows) == (
        [1, 1, 1] + [0] * 9,
        [0] * 12,
    )


def test_native_graph_uses_model_addresses():
    model = build_model(
        {
            "network": {
                "nodes": {"A|": {}, "B": {}},
                "links": {"wire": {"ends": ["A|", "B"], "capacity": 2}},
            },
            "questions": {
                "flow": {"type": "max_flow", "source": "A|", "destination": "B"}
            },
        }
    )
    req = ask(model, "flow")
    prepared = prepare_request(req)
    assert tuple(prepared.network.node_names) == ("A|", "B")
    assert prepared._topology.edge_refs[
        prepared._topology.link_edges[0, 0]
    ] == DirectedLink(0, 0)
    source, target = prepared.network.link_source[0], prepared.network.link_target[0]
    assert (
        prepared.network.node_names[source],
        prepared.network.node_names[target],
    ) == ("A|", "B")


def test_self_link_is_refused_before_statistics():
    with pytest.raises(InputError) as error:
        Network(("A", "B"), (0,), (0,), (1,), (1,))
    assert error.value.path == ("link_target", 0)
    assert error.value.reason == "link ends must be different nodes"
    supported = Network(("A", "B"), (0,), (1,), (1,), (1,))
    assert physical_statistics(supported).mean_degree == 1
