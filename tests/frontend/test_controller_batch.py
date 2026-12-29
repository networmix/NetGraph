"""Installations depend on the exact local graph, measured offers and older loads."""

import netgraph_core as ngc

from ngraph.frontend import _bgp
from ngraph.frontend._placement_cases import ControllerBatch
from ngraph.model.demand import CentralizedTE, Mesh


def test_a_failure_within_one_as_does_not_relay_the_other_seven(monkeypatch):
    domain = "wan"
    routing = CentralizedTE("optimized")
    meshes = {
        f"wan/{key}": (Mesh(f"wan/{key}", 2, routing, admission="none"), i)
        for i, key in enumerate(("first", "later"))
    }
    batch = ControllerBatch(
        domain, meshes, reference=_bgp._controller, inputs=_bgp._inputs
    )

    def part(i, measured=70, ambient=10, failure=False):
        links = ((0, 1, 1, 1, 0 if failure else 100, 100), (0, 1, 2, 2, 120 + i, 120))
        return (
            2,
            links,
            (("wan/later", 0, 1, measured), ("wan/first", 0, 1, 20)),
            (((0, 0), ((0, ambient),)),),
        )

    calls = []
    native = ngc.lay_lsp_parts

    def track(parts):
        calls.append(len(parts))
        return native(parts)

    monkeypatch.setattr(ngc, "lay_lsp_parts", track)

    def check(parts):
        actual = batch.place(parts)
        assert actual == tuple(_bgp._controller(domain, meshes, *p) for p in parts)
        return actual

    normal = [part(i) for i in range(8)]
    initial = check(normal)
    check([part(0, failure=True), *normal[1:]])
    assert check(normal) == initial
    assert check([part(0, ambient=80)])[0] != initial[0]
    check([part(0, measured=80), part(0, measured=80)])
    check([part(0, measured=0)])
    assert calls == [8, 1, 1, 1, 1]


def test_reference_does_not_batch_a_round(monkeypatch):
    from ngraph.frontend._placement_cases import _reference

    def unexpected(*args):
        raise AssertionError("reference entered the batch")

    monkeypatch.setattr(ngc, "lay_lsp_parts", unexpected)
    token = _reference.set(True)
    try:
        batch = ControllerBatch(
            "wan", {}, reference=lambda *args: args[-1], inputs=unexpected
        )
    finally:
        _reference.reset(token)
    assert batch.place([(1, (), (), (42,))]) == ((42,),)


def test_eviction_after_a_round_larger_than_the_cache(monkeypatch):
    mesh = Mesh("wan/a", 1, CentralizedTE("optimized"), admission="none")
    batch = ControllerBatch(
        "wan", {"wan/a": (mesh, 0)}, reference=_bgp._controller, inputs=_bgp._inputs
    )
    batch._limit = 2
    calls = []
    native = ngc.lay_lsp_parts

    def track(parts):
        calls.append(len(parts))
        assert batch._ready.acquire(blocking=False)
        batch._ready.release()
        return native(parts)

    monkeypatch.setattr(ngc, "lay_lsp_parts", track)
    a, b, c = [
        (2, ((0, 1, 1, 1, 10, 10),), (("wan/a", 0, 1, units),), ())
        for units in (1, 2, 3)
    ]
    assert batch.place([a, b, c, a]) == ((((0,),),),) * 4
    assert list(batch._installed) == [c, a]
    batch.place([c])
    batch.place([b])
    assert list(batch._installed) == [c, b]
    batch.place([a])
    assert calls == [3, 1, 1]
