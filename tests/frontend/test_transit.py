"""Authored routing-domain flags travel through the model request."""

import netlab_model as nlm
import pytest
import yaml

import ngraph as ng
from ngraph.frontend import run

TRANSIT = """\
network:
  nodes: {a: {}, x: {}, b: {}}
  links:
    ax: {ends: [a, x], capacity: 10, metric: 1}
    xb: {ends: [x, b], capacity: 10, metric: 1}
    ab: {ends: [a, b], capacity: 4, metric: 10}
domains:
  left: {nodes: a, forwarding: {routing: shortest_paths}}
  right: {nodes: b, forwarding: {routing: shortest_paths}}
  middle: {nodes: x, transit: false}
demands:
  d: {source: a, destination: b, rate: 10}
questions:
  fit: {type: placement, demands: d}
units: {resolution: 1}
"""


def test_transit_yaml(tmp_path):
    for flag, amount, forward in (
        ("true", 10, {"ax": 10, "xb": 10, "ab": 0}),
        ("false", 4, {"ax": 0, "xb": 0, "ab": 4}),
        (None, 4, {"ax": 0, "xb": 0, "ab": 4}),
    ):
        path = tmp_path / "transit.yaml"
        source = TRANSIT.replace(
            "middle: {nodes: x, transit: false}",
            "middle: {nodes: x, forwarding: {routing: shortest_paths}}"
            if flag is None
            else f"middle: {{nodes: x, transit: {flag}}}",
        )
        path.write_text(source)
        for model in (nlm.read_model(path), nlm.build_model(yaml.safe_load(source))):
            request = nlm.ask(model, "fit")
            answer = run(request, outputs=ng.Outputs(loads=True))
            (study,) = answer.studies
            assert study.delivered[0].tolist() == [amount]
            loads = {
                model.links.addresses[row]: dict(
                    zip(
                        model.nodes.address(
                            (request.network.a[i], request.network.b[i])
                        ),
                        (study.from_a[0, i], study.from_b[0, i]),
                        strict=True,
                    )
                )
                for i, row in enumerate(request.network.link_rows)
            }
            assert loads == {
                "ax": {"a": forward["ax"], "x": 0},
                "xb": {"x": forward["xb"], "b": 0},
                "ab": {"a": forward["ab"], "b": 0},
            }


def test_max_flow_question_is_cut_off_when_no_transit_route_is_left():
    document = yaml.safe_load(TRANSIT)
    del document["network"]["links"]["ab"]
    document["questions"]["flow"] = {
        "type": "max_flow",
        "source": "a",
        "destination": "b",
    }
    for transit, expected in ((True, 10), (False, 0)):
        document["domains"]["middle"]["transit"] = transit
        model = nlm.build_model(document)
        request = nlm.ask(model, "flow")
        answer = run(request, outputs=ng.Outputs(edge_flows=True))
        (study,) = nlm.attach(model, request, answer).studies
        assert study.value("flow", 0) == [expected]
        assert answer.native is None
        senders = model.nodes.rows(["a", "x"])
        loads = study.loads(0, model.links.rows(["ax", "xb"]), pair=0)
        assert [row[sender] for row, sender in zip(loads, senders, strict=True)] == [
            expected,
            expected,
        ]


@pytest.mark.parametrize("effect", [None, "down", "drop"])
def test_each_max_flow_pair_reads_the_network_open_to_it(effect):
    # x is closed to a→b. a is open to x→b, which can also go round by it.
    document = yaml.safe_load(TRANSIT)
    document["domains"]["left"]["transit"] = True
    document["questions"]["flow"] = {
        "type": "max_flow",
        "source": ["a", "x"],
        "destination": "b",
        "mode": "pairwise",
    }
    if effect is not None:
        document["failures"] = {"cut": {"links": "ax", "effect": effect}}
        document["questions"]["flow"]["failures"] = "cut"
    model = nlm.build_model(document)
    request = nlm.ask(model, "flow")
    outputs = ng.Outputs(
        residual=True, saturated_boundary_edges=True, calls=True, cost=True
    )
    (study,) = run(request, outputs=outputs, evidence=True).studies
    links, nodes = model.links.addresses, model.nodes.addresses
    network = request.network
    case = len(study.flow) - 1
    residual = [
        {
            links[row]: {
                nodes[network.a[i]]: int(from_a[i]),
                nodes[network.b[i]]: int(from_b[i]),
            }
            for i, row in enumerate(network.link_rows)
        }
        for from_a, from_b in study.case_outputs.residual.values[case]
    ]
    boundary = [
        {(links[edge.link], nodes[edge.from_]) for edge in row.value}
        for row in study.case_outputs.saturated_boundary_edges[case]
    ]
    rows = [row.result for row in study.evidence[case].rows]
    direct = {
        "ab": {"a": 0, "b": 4},
        "ax": {"a": 0, "x": 0},
        "xb": {"x": 0, "b": 0},
    }
    if effect is None:
        assert study.flow[case].tolist() == [4, 14]
        assert residual == [
            direct,
            {
                "ab": {"a": 0, "b": 4},
                "ax": {"a": 10, "x": 6},
                "xb": {"x": 0, "b": 10},
            },
        ]
        assert boundary == [{("ab", "a")}, {("ab", "a"), ("xb", "x")}]
        assert [row.total_cost for row in rows] == [40, 54]
    else:
        assert study.flow[case].tolist() == [4, 10]
        assert residual == [
            direct,
            {
                "ab": {"a": 4, "b": 4},
                "ax": {"a": 0, "x": 0},
                "xb": {"x": 0, "b": 10},
            },
        ]
        assert boundary == [{("ab", "a")}, {("xb", "x")}]
        assert [row.total_cost for row in rows] == [40, 10]
    assert [row.call_delivered_units for row in rows] == study.flow[case].tolist()


def test_pinned_model_refusal_names_the_written_route_and_domain():
    document = TRANSIT.replace(
        "left: {nodes: a, forwarding: {routing: shortest_paths}}",
        "left: {nodes: a, forwarding: {routing: pinned, routes: {fast: {nodes: [a, x, b]}}}}",
    )
    for flag in ("true", "false"):
        request = nlm.ask(
            nlm.build_model(
                yaml.safe_load(document.replace("transit: false", f"transit: {flag}"))
            ),
            "fit",
        )
        if flag == "true":
            assert run(request).studies[0].delivered.tolist() == [[10]]
        else:
            with pytest.raises(nlm.Refused) as refused:
                run(request)
            (issue,) = refused.value.refusals
            assert issue.rule == "rule-refused"
            assert (
                "route 'fast' traverses barred router 'x' in non-transit domain(s) 'middle'"
                in issue.message
            )
            assert issue.places[0].key_path == (
                "domains",
                "left",
                "forwarding",
                "routes",
                "fast",
            )


def test_wcmp_controller_refuses_barred_igp_router_at_its_domain():
    document = yaml.safe_load("""\
units: {resolution: 1}
network:
  nodes: {a: {}, x: {}, y: {}, b: {}}
  links:
    ax: {ends: [a, x], capacity: 10, metric: 1}
    xb: {ends: [x, b], capacity: 10, metric: 1}
    ay: {ends: [a, y], capacity: 4, metric: 5}
    yb: {ends: [y, b], capacity: 4, metric: 5}
domains:
  core:
    nodes: [a, y, b]
    forwarding:
      routing: wcmp_controller
      igp_domain: {nodes: [a, x, y]}
      bgp_edge: {nodes: [b]}
  middle: {nodes: x, transit: false}
demands:
  d: {source: a, destination: b, rate: 8}
questions:
  fit: {type: placement, demands: d}
""")
    core = document["domains"]["core"]["forwarding"]
    middle = document["domains"]["middle"]
    middle["transit"] = True
    assert run(nlm.ask(nlm.build_model(document), "fit")).studies[
        0
    ].delivered.tolist() == [[8]]
    middle["transit"] = False
    core["igp_domain"]["nodes"] = ["a", "y"]
    assert run(nlm.ask(nlm.build_model(document), "fit")).studies[
        0
    ].delivered.tolist() == [[4]]
    core["igp_domain"]["nodes"] = ["a", "x", "y"]
    request = nlm.ask(nlm.build_model(document), "fit")
    with pytest.raises(nlm.Refused) as refused:
        run(request)
    (issue,) = refused.value.refusals
    assert issue.rule == "rule-refused"
    assert issue.message == (
        "WCMP controller for routing domain 'core' has barred router 'x' "
        "in its igp_domain (non-transit domain(s) 'middle'), got 2"
    )
    assert issue.places[0].key_path == ("domains", "core", "forwarding", "igp_domain")


def test_installed_forwarding_reports_residual_and_boundary_with_transit():
    document = yaml.safe_load(TRANSIT)
    document["questions"]["after"] = {
        "type": "placement",
        "demands": "d",
        "forwarding": {"from": "fit"},
    }
    model = nlm.build_model(document)
    outputs = ng.Outputs(residual=True, saturated_boundary_edges=True)
    answers = {}
    for name in ("fit", "after"):
        request = nlm.ask(model, name, answers=answers)
        result = run(request, outputs=outputs)
        answers[name] = nlm.attach(model, request, result)
        (study,) = result.studies
        assert study.delivered.tolist() == [[4]]
        link_rows = request.network.link_rows
        assert [model.links.addresses[row] for row in link_rows] == ["ab", "ax", "xb"]
        readings = study.case_outputs
        assert readings.residual.values.tolist() == [[[[0, 0, 0], [4, 0, 0]]]]
        (cut,) = readings.saturated_boundary_edges[0]
        (edge,) = cut.value
        assert model.links.addresses[edge.link] == "ab"
        assert model.nodes.addresses[edge.from_] == "a"


@pytest.mark.parametrize("grouped", [True, False])
def test_model_pairwise_demand_and_separate_declarations_agree(grouped):
    document = yaml.safe_load("""\
units: {resolution: 1}
network:
  nodes: {s: {}, x: {}, t1: {}, t2: {}}
  links:
    sx: {ends: [s, x], capacity: 10, metric: 1}
    xt1: {ends: [x, t1], capacity: 10, metric: 1}
    xt2: {ends: [x, t2], capacity: 10, metric: 1}
    st2: {ends: [s, t2], capacity: 10, metric: 10}
domains:
  left: {nodes: s, forwarding: {routing: shortest_paths}}
  middle: {nodes: [x, t1], transit: false}
  right: {nodes: t2, transit: false}
questions:
  fit: {type: placement, demands: "**"}
""")
    document["demands"] = (
        {
            "d": {
                "source": "s",
                "destination": ["t1", "t2"],
                "mode": "pairwise",
                "rate": 10,
            }
        }
        if grouped
        else {
            "d1": {"source": "s", "destination": "t1", "rate": 5},
            "d2": {"source": "s", "destination": "t2", "rate": 5},
        }
    )
    model = nlm.build_model(document)
    request = nlm.ask(model, "fit")
    (study,) = run(request, outputs=ng.Outputs(loads=True)).studies
    assert study.delivered[0].tolist() == ([10] if grouped else [5, 5])
    assert {
        model.links.addresses[row]: study.from_a[0, i] + study.from_b[0, i]
        for i, row in enumerate(request.network.link_rows)
    } == {"sx": 5, "xt1": 5, "xt2": 0, "st2": 5}
