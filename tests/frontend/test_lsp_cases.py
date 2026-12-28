"""One native batch and the single-case frontend must publish identical answers."""

import random

import netgraph_core as ngc
import netlab_model as nm
import numpy as np
import pytest

from ngraph import Outputs
from ngraph.frontend import run
from ngraph.frontend._lsp_cases import _reference


def question(tmp_path, seed):
    rng = random.Random(seed)
    links = []
    for i in range(10):
        a, b = (i, (i + 1) % 5) if i < 5 else rng.sample(range(5), 2)
        links.append(
            f"    e{i}: {{ends: [n{a}, n{b}], capacity: {rng.randint(1, 14)}, metric: {rng.randint(1, 3)}}}"
        )
    demands = []
    for i in range(18):
        a, b = rng.sample(range(5), 2)
        demands.append(
            f"  d{i}: {{source: n{a}, destination: n{b}, rate: {rng.randint(1, 17)}, priority: {i % 2}}}"
        )
    count = "{up_to: 3}" if seed % 2 else 3
    source = tmp_path / "input.yaml"
    source.write_text(f"""units: {{resolution: 1}}
network:
  nodes: {{n0: {{}}, n1: {{}}, n2: {{}}, n3: {{}}, n4: {{}}}}
  links:
{chr(10).join(links)}
domains:
  net:
    nodes: '**'
    meshes:
      gold: {{demands: {{match: {{priority: 0}}}}, count: {count}, routing: centralized_te, admission: none}}
      green: {{demands: {{match: {{priority: 1}}}}, count: 2, routing: centralized_te, admission: none}}
demands:
{chr(10).join(demands)}
failures:
  cut: {{any: 1, links: '**', effect: down}}
  ends: {{any: 1, nodes: '**', effect: down}}
questions:
  q: {{type: placement, demands: '**', failures: [cut, ends]}}
""")
    model = nm.read_model(source)
    return model, nm.ask(model, "q")


@pytest.mark.parametrize("seed", range(12))
def test_question_matches_reference(tmp_path, seed, monkeypatch):
    model, req = question(tmp_path, seed)

    def answer():
        return run(req, workers=1, outputs=Outputs(loads=True), evidence=True)

    token = _reference.set(True)
    try:
        expected = answer()
    finally:
        _reference.reset(token)
    calls = []
    original = ngc.place_lsp_cases

    def track(*args, **kwargs):
        calls.append(len(args[2][0]))
        return original(*args, **kwargs)

    monkeypatch.setattr(ngc, "place_lsp_cases", track)
    actual = answer()
    assert calls == [sum(len(s.status) for s in expected.studies)]

    def document(result):
        return nm.project_answers(
            model,
            [nm.attach(model, req, result)],
            versions={"ngraph": "test", "netgraph-core": "test"},
        )

    assert document(actual) == document(expected)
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
    for name in ("loads", "scope_loads", "cost", "drops_by_edge"):
        np.testing.assert_array_equal(
            getattr(actual.native.outputs, name), getattr(expected.native.outputs, name)
        )


def test_native_error_is_not_retried(tmp_path, monkeypatch):
    _, req = question(tmp_path, 0)

    def broken(*args, **kwargs):
        raise RuntimeError("batch failed")

    monkeypatch.setattr(ngc, "place_lsp_cases", broken)
    with pytest.raises(RuntimeError, match="batch failed"):
        run(req, workers=1)
    run(req, workers=1, outputs=Outputs(plan=True))
