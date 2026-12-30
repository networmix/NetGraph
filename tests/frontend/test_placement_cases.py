"""One native batch and the single-case frontend must publish identical answers."""

import random

import netgraph_core as ngc
import netlab_model as nm
import numpy as np
import pytest

from ngraph import Outputs
from ngraph.frontend import LoadSelection, SelectedResult, run
from ngraph.frontend._placement_cases import _reference


def question(tmp_path, seed, mode="mesh", *, drain=False, zero=False):
    rng = random.Random(seed)
    priorities = 1 + seed % 3 if mode == "controlled" else 2
    links = []
    for i in range(10):
        a, b = (i, (i + 1) % 5) if i < 5 else rng.sample(range(5), 2)
        links.append(
            f"    e{i}: {{ends: [n{a}, n{b}], capacity: {0 if zero and i == 0 else rng.randint(1, 14)}, metric: {rng.randint(1, 3)}}}"
        )
    demands = []
    for i in range(18):
        a, b = rng.sample(range(5), 2)
        demands.append(
            f"  d{i}: {{source: n{a}, destination: n{b}, rate: {rng.randint(1, 17)}, priority: {i % priorities}}}"
        )
    count = "{up_to: 3}" if seed % 2 else 3
    source = tmp_path / "input.yaml"
    source.write_text(f"""units: {{resolution: 1}}
network:
  nodes: {{n0: {{}}, n1: {{}}, n2: {{}}, n3: {{}}, n4: {{}}}}
  links:
{chr(10).join(links)}
domains:
  risk:
    domains:
      r0: {{links: [e0, e1, e6], failure: {{}}}}
      r1: {{links: [e3, e5], failure: {{}}}}
  net:
    nodes: '**'
    meshes:
      gold: {{demands: {{match: {{priority: 0}}}}, count: {count}, routing: centralized_te, admission: none}}
      green: {{demands: {{match: {{priority: 1}}}}, count: 2, routing: centralized_te, admission: none}}
demands:
{chr(10).join(demands)}
failures:
  shared: {{any: 1, domains: [risk/r0, risk/r1]}}
  cut: {{any: 1, links: '**', effect: down}}
  ends: {{any: 1, nodes: '**', effect: down}}
questions:
  q: {{type: placement, demands: '**', failures: [cut, ends, shared]}}
""")
    if mode != "mesh":
        routing = (
            "centralized_te, admission: controlled"
            if mode == "controlled"
            else "shortest_paths, admission: none"
        )
        before, tail = source.read_text().split("    meshes:", 1)
        source.write_text(
            before
            + f"    forwarding: {{routing: {routing}}}\ndemands:"
            + tail.split("\ndemands:", 1)[1]
        )
    if drain:
        source.write_text(
            source.read_text()
            .replace("  net:", "  net:\n    drain: {hard: exclude}")
            .replace("failures: [cut, ends, shared]", "maintenance: {work: {any: 1}}")
            + "maintenance:\n  work: {select: {links: e3}, phases: [{drain: hard}]}\n"
        )
    model = nm.read_model(source)
    return model, nm.ask(model, "q")


@pytest.mark.parametrize("seed", range(12))
@pytest.mark.parametrize("stretch", [False, True])
@pytest.mark.parametrize("mode", ["mesh", "ecmp", "controlled"])
def test_question_matches_reference(tmp_path, seed, stretch, monkeypatch, mode):
    model, req = question(tmp_path, seed, mode)

    def answer():
        return run(
            req,
            workers=(1, 4, 8)[seed % 3] if mode != "mesh" else 1,
            outputs=Outputs(
                loads=True, reference_cost=stretch, cost_distribution=stretch
            ),
            evidence=True,
        )

    token = _reference.set(True)
    try:
        expected = answer()
    finally:
        _reference.reset(token)
    calls = []
    original = ngc.place_cases

    def track(*args, **kwargs):
        calls.append(len(args[2][0]))
        return original(*args, **kwargs)

    monkeypatch.setattr(ngc, "place_cases", track)
    actual = answer()
    assert calls == [sum(len(s.status) for s in expected.studies)]

    def document(result):
        return nm.project_answers(
            model,
            [nm.attach(model, req, result)],
            versions={"ngraph": "test", "netgraph-core": "test"},
        )

    assert document(actual) == document(expected)
    controls = []
    for study, baseline in zip(actual.studies, expected.studies, strict=True):
        control = study.evidence[0].rows
        assert isinstance(control, nm.PlacementRows)
        for previous in controls:
            for name, column in control.delivery.items():
                assert not np.shares_memory(column, previous.delivery[name])
        controls.append(control)
        for case, other in zip(study.evidence, baseline.evidence, strict=True):
            assert case.scope_totals == other.scope_totals
            assert case.totals == other.totals
            assert tuple(case.rows) == tuple(other.rows)
            if case is not study.evidence[0]:
                assert case.totals is not study.evidence[0].totals
                assert case.scope_totals is not study.evidence[0].scope_totals
            for name, column in case.rows.delivery.items():
                base = control.delivery[name]
                assert not column.flags.writeable
                assert (column is base) == np.array_equal(column, base)
    for name in (
        "delivered",
        "requested",
        "admitted",
        "termination",
        "source_drops",
        "edge_drops",
    ):
        np.testing.assert_array_equal(
            getattr(actual.native, name), getattr(expected.native, name)
        )
    for name in ("loads", "scope_loads", "cost", "drops_by_edge", "cost_distribution"):
        np.testing.assert_array_equal(
            getattr(actual.native.outputs, name), getattr(expected.native.outputs, name)
        )


def test_native_error_is_not_retried(tmp_path, monkeypatch):
    _, req = question(tmp_path, 0)

    def broken(*args, **kwargs):
        raise RuntimeError("batch failed")

    monkeypatch.setattr(ngc, "place_cases", broken)
    with pytest.raises(RuntimeError, match="batch failed"):
        run(req, workers=1)
    run(req, workers=1, outputs=Outputs(plan=True))


@pytest.mark.parametrize(
    ("native_case", "where"),
    [
        (0, "healthy reference"),
        (1, "study 0, case 0"),
    ],
)
def test_native_batch_error_distinguishes_the_reference_from_a_case(
    tmp_path, monkeypatch, native_case, where
):
    _, req = question(tmp_path, 7, "controlled", drain=True)

    def broken(graph, priorities, cases, **kwargs):
        assert cases[0] == [0, 1]
        raise ValueError(f"case {native_case}: forwarding entry limit exceeded")

    monkeypatch.setattr(ngc, "place_cases", broken)
    with pytest.raises(ValueError) as found:
        run(req, workers=1)
    assert str(found.value) == f"question 'q', {where}: forwarding entry limit exceeded"


_MAINTENANCE_MESH = """units: {resolution: 1}
network:
  nodes: {A: {}, B: {}, C: {}}
  links:
    ab-small: {ends: [A, B], capacity: 4, metric: 2}
    ab-large: {ends: [A, B], capacity: 30, metric: 1}
    bc: {ends: [B, C], capacity: 30}
domains:
  net:
    nodes: '**'
    drain: {hard: exclude}
    meshes:
      one: {demands: '**', count: 1, routing: centralized_te, admission: none}
demands:
  first: {source: A, destination: C, rate: 6}
  second: {source: A, destination: C, rate: 5}
maintenance:
  swap: {select: {links: ab-large}, phases: [{drain: hard}]}
questions:
  q: {type: placement, demands: '**', maintenance: [swap]}
"""


def test_native_batch_error_uses_case_zero_in_the_second_study(tmp_path, monkeypatch):
    source = tmp_path / "input.yaml"
    source.write_text(_MAINTENANCE_MESH)
    model = nm.read_model(source)
    request = nm.ask(model, "q")

    def answer():
        return run(request, workers=1, outputs=Outputs(calls=False), evidence=True)

    document = nm.project_answers(
        model,
        [nm.attach(model, request, answer())],
        versions={"ngraph": "test", "netgraph-core": "test"},
    )
    studies = document["answers"][0]["result"]["studies"]
    assert [[case["index"] for case in study["cases"]] for study in studies] == [
        [0],
        [0],
    ]

    def broken(graph, priorities, cases, **kwargs):
        assert cases[0] == [0, 1]
        assert cases[2] == [1, 0, 1, 2]
        raise ValueError("case 1: forwarding entry limit exceeded: 2 > 1")

    monkeypatch.setattr(ngc, "place_cases", broken)
    with pytest.raises(ValueError) as found:
        answer()
    assert str(found.value) == (
        "question 'q', study 1, case 0: forwarding entry limit exceeded: 2 > 1"
    )


@pytest.mark.parametrize(
    ("removed", "where"),
    [("ab-large", "study 0, case 0"), ("bc", "healthy reference")],
)
def test_plan_error_distinguishes_the_reference_from_a_case(
    tmp_path, monkeypatch, removed, where
):
    text = _MAINTENANCE_MESH.replace(
        "maintenance: [swap]", "maintenance: {swap: {any: 1}}"
    )
    if removed == "bc":
        text = text.replace("links: ab-large", "links: bc")
        text = "".join(
            line
            for line in text.splitlines(keepends=True)
            if not line.startswith("    ab-large:")
        )
    source = tmp_path / "input.yaml"
    source.write_text(text)
    request = nm.ask(nm.read_model(source), "q")

    def broken(graph, replays, **kwargs):
        assert [len(row.program.tunnels) for row in replays] == [1, 1]
        raise ValueError("forwarding entry limit exceeded: 2 > 1")

    monkeypatch.setattr(ngc, "replay_forwarding", broken)
    with pytest.raises(ValueError) as found:
        run(request, workers=1, outputs=Outputs(calls=False, plan=True), evidence=True)
    assert str(found.value) == (
        f"question 'q', {where}: forwarding entry limit exceeded: 2 > 1"
    )


def test_scale_batch_error_names_the_outer_case(tmp_path, monkeypatch):
    question(tmp_path, 7, "ecmp")
    source = tmp_path / "input.yaml"
    source.write_text(
        source.read_text().replace(
            "type: placement", "type: max_scale, resolution: 0.1, up_to: 3"
        )
    )
    request = nm.ask(nm.read_model(source), "q")
    native = ngc.place_cases

    def broken(graph, priorities, cases, **kwargs):
        if cases[2]:
            assert cases[0] == [0]
            raise RuntimeError("case 0: failed to place traffic")
        return native(graph, priorities, cases, **kwargs)

    monkeypatch.setattr(ngc, "place_cases", broken)
    with pytest.raises(RuntimeError) as found:
        run(request, workers=1)
    assert str(found.value) == (
        "question 'q', study 0, case 1 (down 'e0' in failure 'cut'): failed to place traffic"
    )


@pytest.mark.parametrize("mode", ["mesh", "controlled"])
def test_selected_loads_across_studies(tmp_path, monkeypatch, mode):
    _, request = question(tmp_path, 4, mode)
    full = run(request, workers=1, outputs=Outputs(loads=True))
    count = sum(len(s.status) for s in full.studies)
    losses = [
        int(d) for s in full.studies for d in (s.offered - s.delivered).sum(axis=1)
    ]
    groups = [i % 2 for i in range(count)]
    required = [True] + [False] * (count - 1)
    candidates = [1] * (count - 1) + [0]
    selection = LoadSelection(required, groups, candidates)
    with pytest.raises(TypeError):
        run(request, workers=1, load_selection=([1.0] * count, groups, candidates))
    with pytest.raises(TypeError):
        run(request, workers=1, load_selection=(required, required, candidates))
    for reference in (False, True):
        token = _reference.set(reference)
        try:
            result = run(request, workers=1, evidence=True, load_selection=selection)
            assert isinstance(result, SelectedResult)
        finally:
            _reference.reset(token)
        j = 0
        for expected, actual, kept in zip(
            full.studies, result.studies, result.selected_loads, strict=True
        ):
            assert actual.from_a is None
            for i in range(len(expected.status)):
                wanted = required[j] or (
                    candidates[j]
                    and losses[j] > 0
                    and losses[j] == max(losses[j % 2 : -1 : 2])
                )
                assert (i in kept) == bool(wanted)
                if i in kept:
                    np.testing.assert_array_equal(
                        kept[i][..., 0], expected.scope_from_a[i]
                    )
                    np.testing.assert_array_equal(
                        kept[i][..., 1], expected.scope_from_b[i]
                    )
                    assert not kept[i].flags.writeable
                j += 1


@pytest.mark.parametrize("zero", [False, True])
def test_healthy_cost_and_disabled_link_keep_the_batch(tmp_path, monkeypatch, zero):
    model, req = question(tmp_path, 3)
    if zero:
        source = tmp_path / "input.yaml"
        text = source.read_text()
        start = text.index("capacity: ") + len("capacity: ")
        source.write_text(text[:start] + "0" + text[text.index(",", start) :])
        model = nm.read_model(source)
        req = nm.ask(model, "q")

    def answer():
        result = run(
            req,
            outputs=Outputs(reference_cost=True, loads=True),
            workers=1,
            evidence=True,
        )
        return result.native.reference_cost, nm.project_answers(
            model,
            [nm.attach(model, req, result)],
            versions={"ngraph": "test", "netgraph-core": "test"},
        )

    token = _reference.set(True)
    try:
        expected = answer()
    finally:
        _reference.reset(token)
    seen = []
    native = ngc.place_cases

    def track(*args, **kwargs):
        seen.append(1)
        return native(*args, **kwargs)

    monkeypatch.setattr(ngc, "place_cases", track)
    assert answer() == expected
    assert seen == [1]


@pytest.mark.parametrize("drain, zero", [(False, False), (True, False), (False, True)])
def test_controlled_costs_and_mask_preflight(tmp_path, monkeypatch, drain, zero):
    model, req = question(tmp_path, 7, "controlled", drain=drain, zero=zero)
    calls = []
    original = ngc.place_cases

    def track(*args, **kwargs):
        calls.append(args[1][0][0])
        return original(*args, **kwargs)

    monkeypatch.setattr(ngc, "place_cases", track)

    def answer():
        result = run(
            req, workers=3, outputs=Outputs(cost=True, loads=True), evidence=True
        )
        return result.native.outputs.cost, nm.project_answers(
            model,
            [nm.attach(model, req, result)],
            versions={"ngraph": "test", "netgraph-core": "test"},
        )

    token = _reference.set(True)
    try:
        costs, expected = answer()
    finally:
        _reference.reset(token)
    native, actual = answer()
    assert actual == expected
    np.testing.assert_array_equal(native, costs)
    assert calls == ([] if zero else ["controlled"])
