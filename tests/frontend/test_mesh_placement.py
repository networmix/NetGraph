"""File-authored meshes keep their own loads and device facts."""

from pathlib import Path

import netlab_model as n
import pytest

from ngraph import Outputs
from ngraph.frontend import run


def _read(tmp_path: Path, content: str, question: str):
    source = tmp_path / "meshes.yaml"
    source.write_text(content)
    model = n.read_model(source)
    return model, n.ask(model, question)


def test_a_wide_set_design_is_published_exactly(tmp_path):
    ask = (1 << 62) - 1
    model, request = _read(
        tmp_path,
        f"""\
units: {{resolution: 1}}
network:
  nodes: {{s: {{}}, t: {{}}}}
  links: {{st: {{ends: [s, t], capacity: 9}}}}
domains:
  net:
    nodes: '**'
    meshes:
      gold: {{demands: '**', routing: centralized_te, count: 1}}
demands:
  a: {{source: s, destination: t, rate: {ask}}}
  b: {{source: s, destination: t, rate: {ask}}}
  c: {{source: s, destination: t, rate: {ask}}}
questions:
  fit: {{type: placement, demands: '**'}}
""",
        "fit",
    )
    result = run(request, outputs=Outputs(plan=True), evidence=True)
    assert result.studies[0].delivered.tolist() == [[3, 3, 3]]
    document = n.project_answers(
        model,
        [n.attach(model, request, result)],
        versions={"ngraph": "test", "netgraph-core": "test"},
    )
    case = n.unfold_case(document["answers"][0], 0, 0)
    assert [row["result"]["plan"]["design_demand_units"] for row in case["rows"]] == [
        3 * ask
    ] * 3


def test_mesh_scopes_keep_their_own_loads_and_losses(tmp_path):
    model, request = _read(
        tmp_path,
        """\
network:
  nodes: {DC1: {}, DC2: {}}
  links: {wan: {ends: [DC1, DC2], capacity: 710}}
domains:
  backbone:
    nodes: '**'
    forwarding: {routing: shortest_paths}
    meshes:
      gold: {demands: {match: {priority: 0}}, count: 16, routing: centralized_te}
      silver: {demands: {match: {priority: 1}}, count: 16, routing: centralized_te}
      bronze: {demands: {match: {attrs.class: bulk}}, count: {up_to: 8}, routing: centralized_te}
demands:
  web: {source: DC1, destination: DC2, rate: 300, priority: 0}
  search: {source: DC1, destination: DC2, rate: 200, priority: 1}
  backup: {source: DC1, destination: DC2, rate: 500, priority: 2, attrs.class: bulk}
questions: {now: {type: placement, demands: '**'}}
units: {resolution: 0.25}
""",
        "now",
    )
    (study,) = n.attach(
        model, request, run(request, outputs=Outputs(loads=True))
    ).studies
    wan = model.links.rows(["wan"])
    dc1, dc2 = map(int, model.nodes.rows(["DC1", "DC2"]))
    assert study.scopes == tuple(
        ("mesh", f"backbone/{name}") for name in ("bronze", "gold", "silver")
    )
    for scope, amount, loss in zip(
        study.scopes, (210, 300, 200), (290, 0, 0), strict=True
    ):
        assert study.loads(0, wan, scope=scope) == [{dc1: amount, dc2: 0}]
        assert study.value("lost_capacity", 0, scope=scope) == loss
    assert study.loads(0, wan) == [{dc1: 710, dc2: 0}]


@pytest.mark.parametrize("fact", ["true", "false", None])
def test_file_head_switchover_controls_installed_lsp_delivery(tmp_path, fact):
    stated = "{}" if fact is None else "{switchover: " + fact + "}"
    model, request = _read(
        tmp_path,
        f"""\
units: {{resolution: 1}}
network:
  nodes: {{S: {stated}, X: {{}}, Y: {{}}, T: {{}}}}
  links:
    sx: {{ends: [S, X], capacity: 5, metric: 1}}
    xt: {{ends: [X, T], capacity: 5, metric: 1}}
    sy: {{ends: [S, Y], capacity: 10, metric: 1}}
    yt: {{ends: [Y, T], capacity: 10, metric: 2}}
domains:
  net:
    nodes: '**'
    meshes:
      m: {{demands: '**', routing: centralized_te, count: 2}}
demands:
  a: {{source: S, destination: T, rate: 5}}
  b: {{source: S, destination: T, rate: 5}}
failures: {{cut: {{links: xt, effect: down}}}}
questions:
  normal: {{type: placement, demands: '**'}}
  kept:
    type: placement
    demands: '**'
    failures: cut
    forwarding: {{from: normal}}
""",
        "kept",
    )
    if fact is None:
        with pytest.raises(n.Refused) as exc:
            run(request, workers=1)
        (refusal,) = exc.value.refusals
        assert refusal.rule == "missing-fact"
        assert refusal.message == "state whether node S switches over failed LSPs"
        return
    result = run(
        request,
        outputs=Outputs(loads=True, by_tunnel=True, drops_by_edge=True),
        workers=1,
    )
    (study,) = n.attach(model, request, result).studies
    assert sum(study.value("delivered", 0)) == 10
    assert sum(study.value("delivered", 1)) == (10 if fact == "true" else 5)
    sx, sy = model.links.rows(["sx", "sy"])
    sender = int(model.nodes.rows(["S"])[0])
    assert [row[sender] for row in study.loads(1, (sx, sy))] == (
        [0, 10] if fact == "true" else [5, 5]
    )
    outcomes = study.output("by_tunnel", 1)
    assert [{t.status for t in row.value} for row in outcomes] == [
        {"up", "failed" if fact == "true" else "blackholed"},
    ] * 2


@pytest.mark.parametrize("cut", ["cut_circuits", "live_circuits"])
def test_contended_combined_crossing_points_to_the_authored_demand(tmp_path, cut):
    model, request = _read(
        tmp_path,
        """\
units: {resolution: 1}
physical:
  ps: {}
  pm: {}
  cut_circuits: {ends: [ps, pm]}
  live_circuits: {ends: [ps, pm]}
network:
  nodes: {s: {location: ps}, m: {location: pm}, a: {}, b: {}}
  links:
    sm: {ends: [s, m], capacity: 30, metric: 1, via: {cut_circuits: 26, live_circuits: 4}}
    ma_short: {ends: [m, a], capacity: 8, metric: 1}
    ma_wide: {ends: [m, a], capacity: 9, metric: 2}
    ab: {ends: [a, b], capacity: 8, metric: 1}
domains:
  net:
    nodes: '**'
    meshes:
      gold: {demands: '**', routing: centralized_te, count: 1}
demands:
  combine: {source: s, destination: [a, b], mode: combine, rate: 17}
  other: {source: s, destination: m, rate: 10}
failures: {cut: {physical: CUT_PHYSICAL}}
questions:
  normal: {type: placement, demands: '**'}
  kept:
    type: placement
    demands: '**'
    failures: cut
    forwarding: {from: normal}
""".replace("CUT_PHYSICAL", cut),
        "kept",
    )
    healthy_request = n.ask(model, "normal")
    assert run(healthy_request, workers=1).studies[0].delivered.tolist() == [[17, 10]]
    with pytest.raises(n.Refused) as exc:
        run(request, workers=1)
    (refusal,) = exc.value.refusals
    assert refusal.places[0].key_path == ("demands", "combine")
    assert refusal.elements == ("combine",)
    assert refusal.message == (
        f"question 'kept', study 0, case 1 (down {cut!r} in failure 'cut'): "
        "mesh net/gold: an LSP to tail b passes tail a of the same combined destination. "
        "Replay cannot keep the combined claim on a congested direction. "
        "Ask for the tails as separate demands or exclude the crossing"
    )


@pytest.mark.parametrize("combine", [False, True])
def test_answers_publish_the_ingress_of_each_rows_own_pools(tmp_path, combine):
    import io
    import json

    from netlab_model import build_answers

    from ngraph.frontend._answers import execute

    dst = "[T, U]" if combine else "T"
    extra_link = "    s0u: {ends: [S0, U], capacity: 2}" if combine else ""
    extra_row = (
        ""
        if combine
        else "  w2: {source: [S0, S1], destination: T, mode: combine, rate: 6, priority: 1}"
    )
    extra_mesh = (
        ""
        if combine
        else "      silver: {demands: w2, routing: centralized_te, count: 1}"
    )
    path = tmp_path / "pooled.yaml"
    path.write_text(f"""\
units: {{resolution: 1}}
network:
  nodes: {{S0: {{}}, S1: {{}}, T: {{}}, U: {{}}}}
  links:
    s0t: {{ends: [S0, T], capacity: {2 if combine else 10}}}
{extra_link}
domains:
  net:
    nodes: '**'
    meshes:
      gold: {{demands: w1, routing: centralized_te, count: 1}}
{extra_mesh}
demands:
  w1: {{source: [S0, S1], destination: {dst}, mode: combine, rate: {4 if combine else 8}, priority: 0}}
{extra_row}
questions: {{fit: {{type: placement, demands: '**'}}}}
""")
    buf = io.StringIO()
    execute(
        n.read_model(path),
        ("fit",),
        output=buf,
        outputs=Outputs(edge_flows=True, residual=True),
    )
    document = build_answers(json.loads(buf.getvalue()))
    case = n.unfold_case(document["answers"][0], 0, 0)
    rows = case["rows"]
    if combine:
        (row,) = rows
        assert row["result"]["delivered_units"] == 4
        assert row["edge_flows"]["links"] == {
            "s0t": {"S0": 2, "T": 0},
            "s0u": {"S0": 2, "U": 0},
        }
        assert {
            (item["edge"]["tail"], item["edge"]["source"]): item["units"]
            for item in row["edge_flows"]["pool_ingress"]
        } == {("T", "S0"): 2, ("T", "S1"): 0, ("U", "S0"): 2, ("U", "S1"): 0}
    else:
        assert [(row["demand"], row["result"]["delivered_units"]) for row in rows] == [
            ("w1", 8),
            ("w2", 2),
        ]
        assert [row["residual"]["s0t"]["S0"] for row in rows] == [2, 0]
        assert case["residual"] == {"s0t": {"S0": 0, "T": 10}}
        for row, delivered in zip(rows, (8, 2), strict=True):
            assert row["pool"] == {"sources": ["S0", "S1"]}
            assert {
                (item["edge"]["tail"], item["edge"]["source"]): item["units"]
                for item in row["edge_flows"]["pool_ingress"]
            } == {("T", "S0"): delivered, ("T", "S1"): 0}


def test_mesh_scope_carries_both_claims_through_one_fixed_count(tmp_path):
    model, request = _read(
        tmp_path,
        """\
units: {resolution: 1}
network:
  nodes: {DC1: {}, DC2: {}}
  links: {wan: {ends: [DC1, DC2], capacity: 16}}
demands:
  web: {source: DC1, destination: DC2, rate: 8}
  web2: {source: DC1, destination: DC2, rate: 8}
domains:
  backbone:
    nodes: '**'
    forwarding: {routing: shortest_paths}
    meshes:
      gold: {demands: '**', count: 16, routing: centralized_te}
questions: {fit: {type: placement, demands: '**'}}
""",
        "fit",
    )
    (study,) = n.attach(
        model, request, run(request, outputs=Outputs(loads=True))
    ).studies
    (gold,) = study.scopes
    assert gold == ("mesh", "backbone/gold")
    assert study.value("delivered", 0) == [8, 8]
    assert study.value("delivered", 0, scope=gold) == 16
    dc1, dc2 = map(int, model.nodes.rows(["DC1", "DC2"]))
    assert study.loads(0, model.links.rows(["wan"]), scope=gold) == [{dc1: 16, dc2: 0}]


# Two LSPs from S to T carry `large` and `small` together, 18 in all, so each LSP
# offers 9. The set from M to T carries `local`.
OVERSUBSCRIBED = """\
units: {{resolution: 1}}
network:
  nodes: {{S: {{}}, M: {{}}, T: {{}}}}
  links:
    direct: {{ends: [S, T], capacity: 6, metric: 1}}
    first: {{ends: [S, M], capacity: 10, metric: 1}}
    last: {{ends: [M, T], capacity: {last}, metric: 1}}
domains:
  net:
    nodes: '**'
    meshes:
      gold: {{demands: '**', routing: {routing}, count: 2, admission: none}}
demands:
  large: {{source: S, destination: T, rate: 12}}
  small: {{source: S, destination: T, rate: 6}}
  local: {{source: M, destination: T, rate: 3}}
failures:
  cut: {{links: first, effect: down}}
questions:
  fit: {{type: placement, demands: '**', failures: cut}}
"""


def _uncontrolled(tmp_path, routing, last):
    model, request = _read(
        tmp_path, OVERSUBSCRIBED.format(routing=routing, last=last), "fit"
    )
    result = run(request, outputs=Outputs(loads=True), workers=1)
    (study,) = n.attach(model, request, result).studies
    names = model.demands.address(request.demands.rows)
    delivered = [
        dict(zip(names, case, strict=True))
        for case in result.studies[0].delivered.tolist()
    ]
    links = model.links.rows(["direct", "first", "last"])
    loads = [
        [sum(values.values()) for values in study.loads(case, links)]
        for case in range(len(delivered))
    ]
    return delivered, loads


def test_uncontrolled_centralized_mesh_drops_what_the_links_cannot_take(tmp_path):
    """Each LSP offers its share, and a link splits its loss over the claims on it."""
    delivered, loads = _uncontrolled(tmp_path, "centralized_te", last=8)
    # One LSP takes each path: 6 + 3 units meet 6 on `direct`, so 4 + 2 pass.
    # On `last`, 6 + 3 + 3 units meet 8, so 4 + 2 + 2 pass.
    # Without `first`, all 12 + 6 units meet 6 on `direct`.
    assert delivered == [
        {"large": 8, "small": 4, "local": 2},
        {"large": 4, "small": 2, "local": 3},
    ]
    assert loads == [[6, 9, 8], [6, 0, 3]]


def test_uncontrolled_distributed_mesh_loses_the_share_of_a_down_lsp(tmp_path):
    """An LSP that cannot reserve its nominal share carries nothing."""
    delivered, loads = _uncontrolled(tmp_path, "distributed_te", last=14)
    # No LSP of 9 fits on `direct`. One fits on `first` and `last`, the other is down.
    # Without `first`, both are down.
    assert delivered == [
        {"large": 6, "small": 3, "local": 3},
        {"large": 0, "small": 0, "local": 3},
    ]
    assert loads == [[0, 9, 12], [0, 0, 3]]


@pytest.mark.parametrize("admission", ["none", "controlled"])
@pytest.mark.parametrize(
    ("local_repair", "switchover", "cut", "units"),
    [
        # Nobody reacts, so what LSP 0 carried is lost.
        (False, False, "ax", [[1, 0], [1, 2]]),
        (True, False, "xz", [[1, 0], [1, 2]]),
        # The head puts all units on LSP 1, where each demand loses one.
        (True, False, "ax", [[0, 1], [0, 3]]),
        (True, True, "xz", [[0, 1], [0, 3]]),
    ],
)
def test_a_replay_numbers_the_units_of_all_demands_in_one_sequence(
    tmp_path, admission, local_repair, switchover, cut, units
):
    """Demand `a` has unit 0 and demand `b` units 1 to 3, and unit x takes LSP x mod n."""
    model, request = _read(
        tmp_path,
        f"""\
units: {{rate: Gb/s, resolution: 1}}
network:
  nodes: {{A: {{}}, X: {{}}, Y: {{}}, Z: {{}}}}
  links:
    ax: {{ends: [A, X], capacity: 2}}
    ay: {{ends: [A, Y], capacity: 2}}
    xz: {{ends: [X, Z], capacity: 2}}
    yz: {{ends: [Y, Z], capacity: 2}}
rules:
  - nodes: '**'
    set: {{local_repair: {str(local_repair).lower()}, switchover: {str(switchover).lower()}}}
domains:
  net:
    nodes: '**'
    meshes:
      gold: {{demands: '**', routing: centralized_te, count: 2, admission: {admission}}}
demands:
  a: {{source: A, destination: Z, rate: 1}}
  b: {{source: A, destination: Z, rate: 3}}
failures:
  cut: {{links: {cut}}}
questions:
  base: {{type: placement, demands: '**'}}
  cut:
    type: placement
    demands: '**'
    failures: cut
    forwarding: {{from: base}}
    max_loss_ratio: [{{demands: a, limit: 0}}]
""",
        "cut",
    )
    result = run(request, outputs=Outputs(by_tunnel=True))
    answer = n.attach(model, request, result)
    (study,) = answer.studies
    assert [study.value("delivered", case) for case in (0, 1)] == [[1, 3], [0, 2]]
    assert [
        [tunnel.assigned for tunnel in row.value]
        for row in study.output("by_tunnel", 1)
    ] == units
    assert answer.verdict == "violated"
