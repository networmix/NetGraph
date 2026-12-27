"""Location, link identity and metric controls through authored forwarding."""

from fractions import Fraction

import pytest
import yaml
from netlab_model import Index, Refused, ask, attach, build_model, read_model

from ngraph import Outputs
from ngraph.frontend import run
from ngraph.model._typed_network import SyntheticIngress
from tests.frontend.readings import loads_by_end


def _model(links, source, destination, policy, *, nodes, rate=10, q=1, mode=None):
    domain = {"nodes": "**"}
    if "count" in policy:
        domain["meshes"] = {"traffic": {**policy, "demands": "d"}}
    else:
        domain["forwarding"] = policy
    demand = {"source": source, "destination": destination, "rate": rate}
    if mode is not None:
        demand["mode"] = mode
    return {
        "units": {"resolution": q},
        "network": {"nodes": {name: {} for name in nodes}, "links": links},
        "domains": {"net": domain},
        "demands": {"d": demand},
        "questions": {
            "fit": {
                "type": "placement",
                "demands": "d",
            }
        },
    }


def _link(a, b, capacity, metric=1):
    return {"ends": [a, b], "capacity": capacity, "metric": metric}


def _study(model):
    request = ask(model, "fit")
    result = run(request, outputs=Outputs(edge_flows=True))
    (study,) = attach(model, request, result).studies
    return result.native, study


def test_reverse_route_over_one_parallel_link():
    doc = _model(
        {"other": _link("A", "T", 10), "chosen": _link("T", "A", 3)},
        "T",
        "A",
        {"routing": "pinned", "routes": {"p": {"head": "T", "links": ["chosen"]}}},
        nodes=("A", "T"),
    )
    model = build_model(doc)
    request = ask(model, "fit")
    (choice,) = request.forwarding_models[0].routes["p"].links
    other, chosen = model.links.rows(("other", "chosen"))
    assert choice == chosen
    _, study = _study(model)
    assert study.value("delivered", 0) == [3]
    assert loads_by_end(study, 0, (other, chosen)) == ([0, 0], [0, 3])


@pytest.mark.parametrize("kind", ["route", "cycle", "duplicate", "diamond"])
def test_located_route_and_support_checks(tmp_path, kind):
    links = {
        "sa": _link("S", "A", 10),
        "sb": _link("S", "B", 10),
        "at": _link("A", "T", 10),
        "bt": _link("B", "T", 10),
    }
    edges = [
        dict(link=name, **{"from": sender})
        for name, sender in zip(links, ("S", "S", "A", "B"), strict=True)
    ]
    policy = {
        "routing": "pinned",
        "routes": {"p": {"head": "S", "support": "dag"}},
        "supports": {"dag": {"edges": edges}},
    }
    if kind == "route":
        policy = {"routing": "pinned", "routes": {"p": {"links": ["sa", "bt"]}}}
    elif kind == "cycle":
        edges.append({"link": "sa", "from": "A"})
    elif kind == "duplicate":
        edges.append(edges[0].copy())
    path = tmp_path / "study.yaml"
    path.write_text(
        yaml.safe_dump(
            _model(links, "S", "T", policy, nodes=("A", "B", "S", "T")), sort_keys=False
        )
    )
    model = read_model(path)
    if kind == "diamond":
        _, study = _study(model)
        assert study.value("delivered", 0) == [10]
        assert loads_by_end(study, 0, model.links.rows(("sa", "sb", "at", "bt"))) == (
            [0, 0, 5, 5],
            [5, 5, 0, 0],
        )
        return
    with pytest.raises(Refused) as failure:
        _study(model)
    (issue,) = failure.value.refusals
    assert issue.places[0].key_path[:3] == ("domains", "net", "forwarding")
    if kind == "route":
        assert issue.places[0].key_path[3:5] == ("routes", "p")
        assert issue.message == "Write head to choose where this link route starts"
    else:
        assert issue.places[0].key_path[3:5] == ("supports", "dag")
        assert ("cycle" if kind == "cycle" else "duplicate") in issue.message


@pytest.mark.parametrize("costs", [False, True])
def test_effective_metrics_of_a_max_flow(costs):
    # Reading optional cost details must not change authored metrics or routing.
    model = build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {name: {} for name in ("S", "A", "B", "T")},
                "links": {
                    "sa": _link("S", "A", 10, 10),
                    "sb": _link("S", "B", 10),
                    "ba": _link("B", "A", 10),
                    "at": _link("A", "T", 10),
                },
            },
            "questions": {
                "flow": {
                    "type": "max_flow",
                    "source": "S",
                    "destination": "T",
                }
            },
        }
    )
    request = ask(model, "flow")
    rows = model.links.rows(("sa", "sb", "ba", "at"))
    positions = [request.network.link_rows.tolist().index(row) for row in rows]
    assert [request.network.metric.from_a.value_at(i) for i in positions] == [
        10,
        1,
        1,
        1,
    ]
    (study,) = attach(
        model,
        request,
        run(request, outputs=Outputs(edge_flows=True, cost_distribution=costs)),
    ).studies
    assert study.value("flow", 0) == [10]
    assert loads_by_end(study, 0, rows) == (
        [0, 0, 0, 10],
        [0, 10, 10, 0],
    )


@pytest.mark.parametrize(
    "allocation,expect", [("optimized", Fraction(174767, 16384)), ("equal", 4)]
)
def test_counted_optimized_model_pools_combined_sources(allocation, expect):
    doc = _model(
        {"a": _link("S0", "T", 2), "b": _link("S1", "T", 10)},
        ["S0", "S1"],
        "T",
        {
            "routing": "centralized_te",
            "count": 16,
            "source_allocation": allocation,
            "prefer_headroom": True,
        },
        nodes=("S0", "S1", "T"),
        rate=12,
        q="auto",
        mode="combine",
    )
    model = build_model(doc)
    analysis, study = _study(model)
    # LSPs of 0.75 fit 13 times on the link of 10, and the other three take the link of 2.
    # In units of 2^-14, equal shares fill that with 32768 at a total of 174767.
    assert study.value("delivered", 0) == [expect]
    if allocation == "optimized":
        assert analysis._prepared._topology.q == 2**-14
        assert {
            analysis._prepared.network.node_names[ref.source]
            for ref in analysis.ingress
        } == {"S0", "S1"}
        assert loads_by_end(study, 0, model.links.rows(("a", "b"))) == (
            [2, Fraction(141999, 16384)],
            [0, 0],
        )
    else:
        assert analysis.ingress == ()
        assert loads_by_end(study, 0, model.links.rows(("a", "b"))) == (
            [2, 2],
            [0, 0],
        )


@pytest.mark.parametrize(
    "mode,delivered,loads",
    [("combine", 64, [52, 12, 0]), ("pairwise", 48, [32, 16, 0])],
)
def test_ingress_uses_each_demands_mode_and_own_forwarding(mode, delivered, loads):
    doc = _model(
        {
            "s1m": _link("S1", "M", 64),
            "s2m": _link("S2", "M", 16),
            "mt": _link("M", "T", 160),
        },
        ["S1", "S2"],
        "T",
        {"routing": "centralized_te", "count": 16, "prefer_headroom": True},
        nodes=("S1", "S2", "M", "T"),
        rate=64,
        mode=mode,
    )
    model = build_model(doc)
    analysis, study = _study(model)
    topology = analysis._prepared._topology
    attachments = [
        (topology.node_names[ref.source], int(topology.graph.edge_costs()[edge]))
        for edge, ref in enumerate(topology.edge_refs)
        if isinstance(ref, SyntheticIngress)
    ]
    assert attachments == ([("S1", 1), ("S2", 1)] if mode == "combine" else [])
    assert study.value("delivered", 0) == [delivered]
    assert loads_by_end(study, 0, model.links.rows(("s1m", "s2m", "mt"))) == (
        [0, 0, delivered],
        loads,
    )


def test_engine_refusal_uses_the_second_demands_model_place(tmp_path):
    doc = _model(
        {"at": _link("A", "T", 10)},
        "A",
        "T",
        {"routing": "pinned", "routes": {"r": {"nodes": ["A", "T"]}}},
        nodes=("A", "B", "T"),
        rate=1,
    )
    doc["domains"]["net"]["nodes"] = ["A", "T"]
    doc["domains"]["bad"] = {
        "nodes": "B",
        "forwarding": {"routing": "pinned", "routes": {"r": {"nodes": ["B", "T"]}}},
    }
    doc["demands"]["z-bad"] = {"source": "B", "destination": "T", "rate": 1}
    doc["questions"]["fit"]["demands"] = "**"
    path = tmp_path / "owners.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    with pytest.raises(Refused) as err:
        _study(read_model(path))
    (issue,) = err.value.refusals
    assert issue.elements == ("z-bad",)
    assert issue.places[0].key_path == (
        "domains",
        "bad",
        "forwarding",
        "routes",
        "r",
        "nodes",
        Index(1),
    )
    assert "no usable physical hop B->T" in issue.message
    doc["network"]["links"]["bt"] = _link("B", "T", 10)
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    _, study = _study(read_model(path))
    assert study.value("delivered", 0) == [1, 1]


@pytest.mark.parametrize("position", ["group", "child"])
def test_model_share_requires_an_exact_ratio(tmp_path, position):
    child = {"link": "sa", "share": 1}
    group = {"share": 1, "children": [child]}
    operand = child if position == "child" else group
    operand["share"] = "1/10"
    policy = {
        "routing": "wcmp_controller",
        "scope": "group",
        "igp_domain": {"nodes": ["A", "B"]},
        "bgp_edge": {"nodes": ["S", "T"]},
        "forwarding_groups": {
            "hop": {"router": "S", "groups": [group, {"children": [{"link": "sb"}]}]}
        },
    }
    doc = _model(
        {
            "sa": _link("S", "A", 100),
            "sb": _link("S", "B", 100),
            "at": _link("A", "T", 100),
            "bt": _link("B", "T", 100),
        },
        "S",
        "T",
        policy,
        nodes=("S", "A", "B", "T"),
    )
    path = tmp_path / "shares.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    with pytest.raises(Refused) as err:
        _study(read_model(path))
    tail = ("children", Index(0), "share") if position == "child" else ("share",)
    path_to_share = (
        "domains",
        "net",
        "forwarding",
        "forwarding_groups",
        "hop",
        "groups",
        Index(0),
        *tail,
    )
    assert any(
        "finite number" in issue.message
        and any(place.key_path == path_to_share for place in issue.places)
        for issue in err.value.refusals
    )
    operand["share"] = 0.1
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    analysis, study = _study(read_model(path))
    assert study.value("delivered", 0) == [10]
    (table,) = analysis._prepared.rosters["fit"].controller_tables
    (router,) = table.programmed
    assert [member.weight for member in router.members] == (
        [1, 10] if position == "group" else [1, 1]
    )
