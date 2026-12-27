"""The tunnels a controller installs, placed on the topology it sees."""

import copy

import netlab_model as nm
import pytest

from ngraph import frontend

# From A to D: 4 through B, 6 through C and 7 over the link between them.
DOCUMENT = {
    "units": {"rate": "Gb/s", "time": "ms", "resolution": 1},
    "network": {
        "nodes": dict.fromkeys("ABCD", {}),
        "links": {
            "A-B": {"ends": ["A", "B"], "metric": 2, "capacity": 100},
            "A-C": {"ends": ["A", "C"], "metric": 3, "capacity": 100},
            "B-C": {"ends": ["B", "C"], "metric": 2, "capacity": 100},
            "B-D": {"ends": ["B", "D"], "metric": 2, "capacity": 25},
            "C-D": {"ends": ["C", "D"], "metric": 3, "capacity": 100},
        },
    },
    "rules": [
        {
            "nodes": "**",
            "set": {
                "detection_time": 20,
                "fib_update_time": 50,
                "local_repair": True,
                "switchover": False,
            },
        },
        {"links": "**", "set": {"delay": 1}},
    ],
    "domains": {
        "wan": {
            "nodes": "**",
            "spf_delay": 10,
            "controller_delay": 1000,
            "forwarding": {"routing": "shortest_paths", "admission": "none"},
            "meshes": {
                "gold": {
                    "demands": "gold",
                    "count": 2,
                    "routing": "centralized_te",
                    "admission": "none",
                },
                "bulk": {
                    "demands": "bulk",
                    "count": 1,
                    "routing": "centralized_te",
                    "admission": "none",
                },
            },
        }
    },
    "demands": {
        "gold": {"source": "A", "destination": "D", "rate": 40, "priority": 0},
        "bulk": {"source": "A", "destination": "D", "rate": 10, "priority": 1},
    },
    "failures": {"cut": {"links": "A-B", "effect": "down"}},
    "questions": {
        "loss": {
            "type": "loss_over_time",
            "demands": "**",
            "failures": "cut",
            "horizon": 60000,
        }
    },
}


@pytest.fixture(scope="module")
def request_():
    return nm.ask(nm.build_model(copy.deepcopy(DOCUMENT)), "loss")


def place(
    request, rates, *, gone=(), one_way=(), metrics=None, loads=None, installed=()
):
    """Offers from A to D by mesh, less some links, as (mesh, path, numbers of LSPs)."""
    model, cols = request.model, request.network
    names = dict(
        zip(cols.leaves.tolist(), model.nodes.address(cols.leaves), strict=True)
    )
    rows = {name: row for row, name in names.items()}
    links = {}
    topology = []
    for i, (link, a, b) in enumerate(
        zip(cols.link_rows.tolist(), cols.a.tolist(), cols.b.tolist(), strict=True)
    ):
        name = f"{names[a]}-{names[b]}"
        links[link] = name
        for side, node in enumerate((a, b)):
            if name in gone or name in one_way and side:
                continue
            metric = (metrics or {}).get(name, int(cols.metric.from_a.value_at(i)))
            capacity = cols.capacity.from_a.value_at(i)
            taken = () if side else tuple((loads or {}).get(name, ()))
            topology.append(nm.TopologyEdge(link, node, metric, capacity, taken))
    offers = [
        nm.TunnelOffer(mesh, rows["A"], rows["D"], rate) for mesh, rate in rates.items()
    ]
    before = [
        nm.Tunnel(
            mesh,
            rows["A"],
            rows["D"],
            tuple(link for name in path for link in links if links[link] == name),
            lsps,
        )
        for mesh, path, lsps in installed
    ]
    tunnels = frontend.place_tunnels(request, topology, offers, before)
    assert all((names[t.head], names[t.tail]) == ("A", "D") for t in tunnels)
    return [(t.mesh, [links[link] for link in t.links], t.lsps) for t in tunnels]


def test_a_later_priority_takes_the_capacity_the_first_leaves(request_):
    # The second tunnel of 20 and the bulk tunnel of 10 do not fit B-D of 25.
    assert place(request_, {"gold": 40, "bulk": 10}) == [
        ("gold", ["A-B", "B-D"], (0,)),
        ("gold", ["A-C", "C-D"], (1,)),
        ("bulk", ["A-C", "C-D"], (0,)),
    ]


def test_offers_keep_their_owners_when_the_priorities_are_reversed(request_):
    assert place(request_, {"bulk": 10, "gold": 40}) == [
        ("bulk", ["A-C", "C-D"], (0,)),
        ("gold", ["A-B", "B-D"], (0,)),
        ("gold", ["A-C", "C-D"], (1,)),
    ]


def test_an_offer_of_zero_gets_tunnels_and_equal_paths_become_one(request_):
    assert place(request_, {"gold": 0, "bulk": 0}) == [
        ("gold", ["A-B", "B-D"], (0, 1)),
        ("bulk", ["A-B", "B-D"], (0,)),
    ]


@pytest.mark.parametrize(
    ("loads", "bulk"),
    [
        # Bulk is younger than priority 0 and shares its own priority with others.
        ({"A-B": [(0, None, 95)]}, ["A-C", "C-D"]),
        ({"B-D": [(0, None, 20)]}, ["A-C", "C-D"]),
        ({"A-B": [(1, None, 95), (2, None, 95)]}, ["A-B", "B-D"]),
    ],
)
def test_older_traffic_outside_the_tunnels_takes_its_capacity_first(
    request_, loads, bulk
):
    assert place(request_, {"gold": 0, "bulk": 10}, loads=loads) == [
        ("gold", ["A-B", "B-D"], (0, 1)),
        ("bulk", bulk, (0,)),
    ]


@pytest.mark.parametrize(
    ("lsps", "bulk"),
    [
        # Gold keeps its tunnels, and the link has carried only 10 of their traffic.
        (((0,), (1,)), ["A-B", "B-D"]),
        # Gold moves, so the plan of 20 on B-D counts and leaves 5.
        (((1,), (0,)), ["A-C", "C-D"]),
    ],
)
def test_tunnels_that_stay_take_what_was_measured(request_, lsps, bulk):
    installed = [
        ("gold", ["A-B", "B-D"], lsps[0]),
        ("gold", ["A-C", "C-D"], lsps[1]),
    ]
    loads = {"A-B": [(0, "wan/gold", 10)], "B-D": [(0, "wan/gold", 10)]}
    assert place(
        request_, {"gold": 40, "bulk": 10}, loads=loads, installed=installed
    ) == [
        ("gold", ["A-B", "B-D"], (0,)),
        ("gold", ["A-C", "C-D"], (1,)),
        ("bulk", bulk, (0,)),
    ]


def test_loads_above_what_older_tunnels_leave_close_a_link(request_):
    # Gold of 80 leaves 20 on A-C, and 90 of priority 0 were there before it moved.
    assert place(
        request_, {"gold": 80, "bulk": 5}, loads={"A-C": [(0, None, 90)]}, gone=["B-D"]
    )[-1] == ("bulk", ["A-B", "B-C", "C-D"], (0,))


@pytest.mark.parametrize(
    "change",
    [
        {"gone": ["A-B"]},
        {"metrics": {"A-B": 9}},
        # Known from one end only, as before an IGP adjacency comes up.
        {"one_way": ["A-B"]},
    ],
)
def test_the_given_topology_replaces_the_written_one(request_, change):
    assert place(request_, {"gold": 10}, **change) == [("gold", ["A-C", "C-D"], (0, 1))]


def test_an_unreachable_tail_gets_no_tunnel(request_):
    assert place(request_, {"gold": 10}, gone=["B-D", "C-D"]) == []


def test_a_forecast_admits_the_tunnels_it_lays():
    # Without the way through C, B-D of 25 has room for gold only.
    doc = copy.deepcopy(DOCUMENT)
    meshes = doc["domains"]["wan"]["meshes"]
    loss = nm.ask(nm.build_model(doc), "loss")
    offers = {"gold": 24, "bulk": 10}
    assert place(loss, offers, gone=["C-D"]) == [
        ("gold", ["A-B", "B-D"], (0, 1)),
        ("bulk", ["A-B", "B-D"], (0,)),
    ]
    for mesh in meshes.values():
        mesh["traffic_matrix"] = "forecast"
    loss = nm.ask(nm.build_model(doc), "loss")
    assert place(loss, {"gold": 25, "bulk": 10}, gone=["C-D"]) == [
        ("gold", ["A-B", "B-D"], (0, 1))
    ]
