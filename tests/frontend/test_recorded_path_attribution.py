"""Recorded replay keeps final wire loads per walk and publishes their sums."""

from types import SimpleNamespace

import pytest
from netlab_model import (
    Place,
    Refusal,
    Refused,
    TableVisit,
    ask,
    build_model,
    view_digest,
)

from ngraph import InputError, Outputs, frontend
from ngraph.analysis import _table_replay
from ngraph.analysis._table_replay import deliver


def _recorded_request(fast, slow, rates):
    document = {
        "units": {"resolution": 1},
        "network": {
            "nodes": {"s": {}, "t": {}},
            "links": {
                name: {"ends": ["s", "t"], "capacity": capacity}
                for name, capacity in (("fast", fast), ("slow", slow))
            },
        },
        "domains": {
            "one": {
                "nodes": ["s", "t"],
                "forwarding": {"routing": "shortest_paths", "admission": "none"},
            }
        },
        "demands": {
            name: {"source": "s", "destination": "t", "rate": rate}
            for name, rate in rates.items()
        },
    }
    digest = view_digest(build_model(document))
    document["questions"] = {
        "replay": {
            "type": "placement",
            "demands": "**",
            "forwarding": {"table": "installed"},
        }
    }
    document["results"] = {
        "installed": {
            "model": {"digest": digest},
            "forwarding": [
                {
                    "node": "s",
                    "domain": "one",
                    "destination": "t",
                    "next_hops": [{"link": "fast"}, {"link": "slow"}],
                },
                {"node": "t", "domain": "one", "destination": "t", "action": "receive"},
            ],
        }
    }
    return ask(build_model(document), "replay")


@pytest.mark.parametrize(("fast", "slow"), [(1, 2), (2, 1)])
def test_two_arcs_into_one_recorded_receiving_visit(fast, slow):
    request = _recorded_request(fast, slow, {"traffic": 4})
    ((replay,),) = request.replays
    (walk,) = replay.target.walks
    assert walk == (
        TableVisit("next_hops", ((1, 0, 1), (1, 2, 1)), (0, 1)),
        TableVisit("receive", (), (0, 1)),
    )

    # Each directed wire has one sending row in the walk, so the final
    # wire loads also distinguish the units on the two visit arcs.
    (traffic,) = deliver((walk,), (4,), {0: fast, 2: slow})
    assert (traffic.delivered, traffic.path, traffic.loads) == (
        3,
        0,
        {0: fast, 2: slow},
    )
    (study,) = frontend.run(request, outputs=Outputs(loads=True), workers=1).studies
    assert study.delivered.tolist() == [[3]]
    assert study.leaf_amounts["delivered"].tolist() == [[3]]
    assert study.from_a.tolist() == [[fast, slow]]
    assert study.from_b.tolist() == [[0, 0]]

    message = "recorded-table replay does not expose final path attribution, got True"
    place = Place("<records#1>", 0, 0, ("questions", "replay", "forwarding", "table"))
    with pytest.raises(Refused) as found:
        frontend.run(request, outputs=Outputs(cost_distribution=True), workers=1)
    assert type(found.value) is Refused
    assert (
        str(found.value) == f"{message} (<records#1>/questions/replay/forwarding/table)"
    )
    assert found.value.refusals == (
        Refusal("engine-refused", message, (place,), ("replay",)),
    )
    cause = found.value.__cause__
    assert type(cause) is InputError
    assert cause.path == ("outputs", "cost_distribution")
    assert str(cause) == f"outputs.cost_distribution: {message}"


def test_two_demands_publish_link_loads_summed_over_their_walks():
    request = _recorded_request(10, 10, {"x": 4, "y": 2})
    ((replay,),) = request.replays
    traffic = deliver(replay.target.walks, (4, 2), {0: 10, 2: 10})
    assert [(walk.delivered, walk.loads) for walk in traffic] == [
        (4, {0: 2, 2: 2}),
        (2, {0: 1, 2: 1}),
    ]

    # The published numbers alone cannot distinguish these two rows
    # from x carrying 3 and 1 while y carries 0 and 2.
    (study,) = frontend.run(request, outputs=Outputs(loads=True), workers=1).studies
    assert study.leaf_amounts["delivered"].tolist() == [[4, 2]]
    assert study.from_a.tolist() == [[3, 3]]
    assert study.scope_from_a.tolist() == [[[3, 3]]]


def test_a_ring_that_repeats_itself_ends_soon(monkeypatch):
    """Two walks lose traffic to each other on three links, and their states repeat with a
    period above two. That is known long before the limit of 64 rounds for each link."""

    def walk(*wires):
        forward = [
            SimpleNamespace(action="", arcs=((i, wire, 1),))
            for i, wire in enumerate(wires, 1)
        ]
        return (*forward, SimpleNamespace(action="receive", arcs=()))

    rounds = []
    trace = _table_replay._trace
    monkeypatch.setattr(
        _table_replay, "_trace", lambda *args: rounds.append(args) or trace(*args)
    )
    with pytest.raises(_table_replay.SharingFailure, match="round limit") as error:
        deliver((walk(0, 1, 2), walk(2, 0, 1)), (1, 2), {0: 1, 1: 1, 2: 2})
    assert (error.value.rows, error.value.wires) == ((0, 1), (0, 1, 2))
    assert len(rounds) < 64
