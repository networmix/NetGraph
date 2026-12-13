"""Recorded hop spellings and the local wires they select."""

from pathlib import Path

import pytest
from netlab_model import (
    BoundTable,
    Refused,
    ask,
    attach,
    read_model,
    view_digest,
    write_model,
)

from ngraph import frontend

_INPUT = """
network:
  nodes: {s: {}, a: {}, m: {}, z: {}}
  links:
    fan: {ends: [s, [a, z]], capacity: 10}
    mid: {ends: [s, m], capacity: 10}
domains:
  one: {nodes: [s, a, m, z], links: [fan, mid], forwarding: {routing: shortest_paths, admission: none}}
demands:
  traffic: {source: s, destination: z, rate: 3}
results:
  given:
    model: {digest: DIGEST, producer: local fixture}
    forwarding:
      - {node: s, domain: one, destination: z, next_hops: HOPS}
      - {node: a, domain: one, destination: z, action: drop}
      - {node: m, domain: one, destination: z, action: drop}
      - {node: z, domain: one, destination: z, action: receive}
questions:
  fit:
    type: placement
    demands: traffic
    forwarding: {table: given, domain: {s: one}}
"""


def test_hop_sorts_by_first_wire_and_keeps_all_local_wires(tmp_path: Path) -> None:
    # The order of the wires is fan to a, mid to m, fan to z.
    source = tmp_path / "model.yaml"
    source.write_text(_INPUT.split("results:")[0])
    digest = view_digest(read_model(source))
    document = _INPUT.replace("DIGEST", digest)
    source.write_text(document.replace("HOPS", "[{link: mid}, {link: fan}]"))
    with pytest.raises(Refused, match="Name one wire"):
        ask(read_model(source), "fit")
    hops = "[{link: mid}, {link: fan, from: s, to: z}, {link: fan, from: s, to: a}]"
    source.write_text(document.replace("HOPS", hops))
    model = read_model(source)
    source.write_text(write_model(model))
    request = ask(read_model(source), "fit")
    table = request.forwarding
    assert isinstance(table, BoundTable)
    assert table.digest == digest
    router = int(model.nodes.rows(("s",))[0])
    (key,) = (key for key in table.keys if key.node == router)
    assert tuple(model.links.identity(link) for link in key.hops) == (
        "fan (a, s)",
        "mid (m, s)",
        "fan (s, z)",
    )
    assert request.solver == "netgraph"
    assert request.forwarding_models[0].admission == "none"
    assert request.domain == {"s": "one"}
    # Three equal hops take a third each; the hops to a and m drop theirs.
    study = attach(request.model, request, frontend.run(request)).studies[0]
    assert study.value("delivered", 0) == [1]
    assert study.leaf_value("dropped", 0) == [2]
