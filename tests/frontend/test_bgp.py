"""Settled BGP, with and without a controller in each AS."""

import itertools
import random

import netlab_model as nm
import pytest
from netlab_sim import frontend as sim
from netlab_sim.bgp import tunnel_pairs

import ngraph as ng
from ngraph import frontend
from ngraph.frontend import _bgp
from ngraph.frontend._bgp_history import Part
from ngraph.model.demand import CentralizedTE, Mesh


def _planes(igp="shortest_paths", meshes=True):
    nodes = {name: {"asn": n} for n, name in enumerate("ABC", 1)}
    links = {}
    for i in range(3):
        for site in "abc":
            router = f"{site}{i}"
            nodes[router] = {"asn": 10 + i}
            links[router] = {"ends": [site.upper(), router], "capacity": 100}
        for pair in ("ab", "ac", "cb"):
            links[f"{pair}{i}"] = {
                "ends": [f"{s}{i}" for s in pair],
                "capacity": 20,
                "metric": 10,
            }
    wan = {
        "nodes": "**",
        "spf_delay": 10,
        "decision_delay": 10,
        "controller_delay": 1000,
        "forwarding": {"routing": "bgp", "igp": igp, "admission": "none"},
    }
    classes = ("high", "middle", "low")
    if meshes:
        wan["meshes"] = {
            c: {
                "demands": c,
                "count": 4,
                "routing": "centralized_te",
                "admission": "none",
            }
            for c in classes
        }
    return {
        "units": {"resolution": 1, "time": "ms"},
        "network": {"nodes": nodes, "links": links},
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
        "domains": {"wan": wan},
        "demands": {
            c: {"source": "A", "destination": "B", "rate": rate, "priority": i}
            for i, (c, rate) in enumerate(zip(classes, (24, 36, 48), strict=True))
        },
        "failures": {"out": {"nodes": "a0", "effect": "down"}},
        "questions": {
            "static": {"type": "placement", "demands": "**", "failures": "out"},
            "timed": {
                "type": "loss_over_time",
                "demands": "**",
                "failures": "out",
                "horizon": 60000,
            },
            "scale": {
                "type": "max_scale",
                "demands": "**",
                "resolution": 1,
                "up_to": 3,
            },
        },
    }


def _result(model, question="static"):
    request = nm.ask(model, question)
    answer = frontend.run(
        request,
        workers=1,
        outputs=ng.Outputs(loads=True, edge_flows=True, by_tunnel=True),
        evidence=True,
    )
    nm.attach(model, request, answer)
    return answer.studies[0]


_CAUSES = "lost_path", "lost_capacity"


def _settled(study, case):
    """Each quantity of each leaf, and the load of both directions of each link."""
    leaves = {
        (leaf.demand, leaf.expansion, name): int(study.leaf_amounts[name][case][i])
        for i, leaf in enumerate(study.leaves)
        for name in ("offered", "delivered", "excused", *_CAUSES)
    }
    grid = zip(study.from_a[case], study.from_b[case], strict=True)
    return leaves, [int(load) for pair in grid for load in pair]


def _runs(model, question="timed"):
    """The same readings at the end of each run of a time question."""
    request = nm.ask(model, question)
    controller = None
    if request.controller is not None:

        def controller(read):
            return frontend.place_tunnels(request, read.topology, read.offers)

    answer = sim.run(
        request,
        controller=controller,
        outputs=sim.Outputs(loads=True, delivery=True),
    )
    nm.attach(model, request, answer)
    row = {name: i for i, name in enumerate(model.demands.addresses)}
    position = {int(demand): i for i, demand in enumerate(request.demands.rows)}
    for run in answer.studies[0].runs:
        horizon = request.time.horizon
        assert run.covered == (0, horizon) and "stable_from" in run.convergence
        leaves = {}
        for rates in run.delivery:
            if rates["interval"][1] != horizon:
                continue
            key = position[row[rates["leaf"]["demand"]]], rates["leaf"]["expansion"]
            capacity = rates["loss"].get("capacity", 0)
            lost = sum(rates["loss"].values()) - capacity, capacity
            for name in ("offered", "delivered", "excused"):
                leaves[*key, name] = rates[name]
            leaves.update(
                {(*key, name): n for name, n in zip(_CAUSES, lost, strict=True)}
            )
        yield leaves, [load[-1].value for load in run.loads[0].directions]


@pytest.mark.parametrize("igp", ["shortest_paths", "open_r"])
def test_meshes_follow_each_as_and_match_the_converged_agent(igp):
    model = nm.build_model(_planes(igp))
    study = _result(model)
    assert study.delivered.tolist() == [[24, 36, 48], [24, 36, 20]]
    assert _result(model, "scale").scale == (1,)
    assert [_settled(study, case) for case in (0, 1)] == list(_runs(model))


def test_planes_with_one_as_number_have_no_lsps_between_them(monkeypatch):
    listed = []

    def pairs(*args):
        listed.append(tunnel_pairs(*args))
        return listed[-1]

    monkeypatch.setattr(_bgp, "tunnel_pairs", pairs)
    doc = _planes()
    expected = _result(nm.build_model(doc))
    for name, node in doc["network"]["nodes"].items():
        if name[0] in "abc":
            node["asn"] = 10
    model = nm.build_model(doc)
    study = _result(model)
    assert [_settled(study, i) for i in (0, 1)] == [
        _settled(expected, i) for i in (0, 1)
    ]
    assert [_settled(study, i) for i in (0, 1)] == list(_runs(model))
    # Three meshes in three planes with three borders each.
    assert len(listed) == 2 and listed[0] == listed[1] and len(listed[0]) == 3 * 3 * 6


def test_a_withdrawal_only_changes_routes_using_that_exit():
    doc = _planes(meshes=False)
    doc["failures"]["out"] = {"links": "b0", "effect": "down"}
    doc["demands"]["low"].update(destination="C")
    model = nm.build_model(doc)
    first = [model.links.addresses.index(f"a{i}") for i in range(3)]
    # The demand to C keeps a third in every plane. Each demand splits by itself.
    assert _result(model).from_a[:, first].tolist() == [[36, 36, 36], [16, 46, 46]]


def test_silent_drop_does_not_withdraw_a_port():
    doc = _planes()
    doc["failures"]["out"] = {"links": "a0", "effect": "drop"}
    study = _result(nm.build_model(doc))
    assert study.delivered.tolist() == [[24, 36, 48], [16, 24, 32]]


def test_an_installation_cycle_has_no_successful_result(monkeypatch):
    # A controller alternating between two programs on different readings.
    original = _bgp._Routes.place

    def place(routes, *reading):
        program = {} if getattr(routes, "active", False) else original(routes, *reading)
        routes.active = bool(program)
        return program

    monkeypatch.setattr(_bgp._Routes, "place", place)
    doc = _planes()
    # Both segments must carry traffic before the second AS can be measured.
    doc["network"]["nodes"]["A"]["asn"] = 33
    doc["network"]["nodes"]["origin"] = {"asn": 33}
    doc["network"]["links"]["start"] = {
        "ends": ["origin", "A"],
        "capacity": 200,
        "metric": 1,
    }
    for demand in doc["demands"].values():
        demand["source"] = "origin"
    study = _result(nm.build_model(doc))
    assert study.status == ("failed", "failed")
    assert "repeat" in study.case_outputs.failures[0].message


def test_only_tunnels_that_traffic_can_enter_are_laid(monkeypatch):
    """Plane 0 leaves for B at b0, and at c0 once b0 has lost its link. Compare with laying all tunnels."""
    doc = _planes()
    doc["network"]["links"]["ac0"]["metric"] = 20
    doc["network"]["links"]["c0-B"] = {"ends": ["c0", "B"], "capacity": 100}
    doc["failures"]["out"] = {"links": "b0"}
    model = nm.build_model(doc)
    nodes = {address: i for i, address in enumerate(model.nodes.addresses)}
    detour = "wan/high", nodes["a0"], nodes["c0"]
    place, laid = _bgp._Routes.place, []

    def placing(routes, offers, loads):
        laid[-1].append(offers)
        return place(routes, offers, loads)

    monkeypatch.setattr(_bgp._Routes, "place", placing)

    class Everything:
        def __contains__(self, tunnel):
            return True

    studies = []
    entered = _bgp._tunnels_on_the_way
    for used in entered, lambda rows: Everything():
        monkeypatch.setattr(_bgp, "_tunnels_on_the_way", used)
        laid.append([])
        studies.append(_result(model))
    few, every = studies
    assert few.delivered.tolist() == every.delivered.tolist()
    assert few.status == every.status == ("ok", "ok")
    assert detour not in laid[0][0]
    assert max(map(len, laid[0])) < min(map(len, laid[1]))


def test_a_gate_reads_prepends_even_when_its_base_is_the_only_state():
    doc = _planes("open_r")
    doc["domains"]["wan"]["drain"] = {"soft": {"metric": 50, "as_path_prepend": 2}}
    doc["maintenance"] = {
        "drain": {
            "select": {"links": "b0"},
            "phases": [{"drain": "soft"}],
            "duration": 240000,
            "order": [],
        }
    }
    del doc["questions"]["timed"]["failures"]
    del doc["questions"]["static"]["failures"]
    doc["questions"]["timed"]["maintenance"] = ["drain"]
    model = nm.build_model(doc)
    timed = nm.ask(model, "timed")
    tasks = timed.time.maintenance[0].tasks
    base = nm.TimeCaseResolver(model).resolve((), tasks=[(task, 0) for task in tasks])
    request = nm.ask(model, "static", base=base)
    answer = frontend.run(request, outputs=ng.Outputs(loads=True), evidence=True)
    nm.attach(model, request, answer)
    (study,) = answer.studies
    assert study.from_a[0, model.links.addresses.index("a0")] == 0
    assert study.delivered.tolist() == [[24, 36, 20]]


def test_a_live_pair_without_a_path_is_not_excused():
    doc = _planes()
    doc["failures"]["out"] = {
        "nodes": ["a0", "a1", "a2"],
        "effect": "down",
        "any": "all",
    }
    doc["demands"]["low"].update(source="a0")
    study = _result(nm.build_model(doc))
    rows = {name: study.leaf_amounts[name][1].tolist() for name in study.leaf_amounts}
    assert rows["excused"] == [0, 0, 48]
    assert rows["lost_path"] == [24, 36, 0] and rows["delivered"] == [0, 0, 0]


def _network(nodes, links, flows, meshes):
    doc = _planes(meshes=False)
    doc["network"] = {
        "nodes": {n: {"asn": asn} for n, asn in nodes.items()},
        "links": {
            name: dict(ends=[a, b], capacity=c, metric=m) for name, a, b, c, m in links
        },
    }
    doc["demands"] = {
        name: dict(source=a, destination=b, rate=rate, priority=p)
        for name, a, b, rate, p in flows
    }
    doc["domains"]["wan"]["meshes"] = {
        name: dict(
            demands=items, count=count, routing="centralized_te", admission="none"
        )
        for name, items, count in meshes
    }
    doc["failures"] = {}
    doc["questions"] = {"static": dict(type="placement", demands="**", max_loss=0)}
    return doc


@pytest.mark.parametrize("igp", ["shortest_paths", "open_r"])
@pytest.mark.parametrize("missing", ["capacity", "down"])
def test_internal_igp_detours_around_a_link_that_lost_one_direction(igp, missing):
    doc = _network(
        {"A": 1, "B": 1, "C": 1},
        [("ab", "A", "B", 100, 1), ("ac", "A", "C", 100, 3), ("bc", "B", "C", 100, 3)],
        [("d", "A", "B", 80, 0)],
        [],
    )
    doc["domains"]["wan"]["forwarding"]["igp"] = igp
    case = 0
    if missing == "capacity":
        doc["network"]["links"]["ab"]["capacity"] = {"A": 100, "B": 0}
    else:
        doc["failures"]["cut"] = {"links": "ab", "from": "B", "effect": "down"}
        doc["questions"]["static"]["failures"] = "cut"
        case = 1
    study = _result(nm.build_model(doc))
    assert study.delivered[case].tolist() == [80]
    assert study.from_a[case].tolist() == [0, 80, 0]
    assert study.from_b[case].tolist() == [0, 0, 80]
    if case:
        assert study.from_a[0].tolist() == [80, 0, 0]


def _crossing(links, rates):
    # The demands cross the two ASes in opposite order. Each controller
    # sees the traffic that survived the other one's bottleneck.
    nodes = {a + b: n for a, n in [("p", 10), ("q", 20)] for b in "abcdmn"}
    nodes.update(X=901, X2=902, Y=903, Y2=904)
    return _network(
        nodes,
        links,
        [("u", "X", "Y2", rates[0], 0), ("v", "Y", "X2", rates[1], 0)],
        [("m", ["u", "v"], 1)],
    )


def test_idle_border_pairs_take_nothing_from_the_others(monkeypatch):
    # The placement alone is under test. See the next tests for its refusal here.
    monkeypatch.setattr(_bgp, "parts_with_a_way_back", lambda *_: None)
    doc = _crossing(
        [
            ("pam", "pm", "pa", 60, 3),
            ("pnb", "pn", "pd", 60, 1),
            ("pcm", "pb", "pa", 16, 3),
            ("pnd", "pn", "pc", 60, 1),
            ("pmn", "pa", "pn", 24, 1),
            ("pab", "pm", "pd", 1, 10),
            ("pcd", "pb", "pc", 26, 10),
            ("qam", "qb", "qm", 60, 3),
            ("qnb", "qd", "qa", 60, 1),
            ("qcm", "qc", "qm", 15, 3),
            ("qnd", "qd", "qn", 60, 1),
            ("qmn", "qm", "qd", 23, 1),
            ("qab", "qb", "qa", 4, 10),
            ("qcd", "qc", "qn", 22, 10),
            ("X-in", "X", "pm", 60, 1),
            ("U-pq", "pd", "qc", 60, 1),
            ("Y2-out", "qn", "Y2", 60, 1),
            ("Y-in", "Y", "qb", 60, 1),
            ("V-qp", "qa", "pb", 60, 1),
            ("X2-out", "pc", "X2", 60, 1),
        ],
        (22, 23),
    )
    model = nm.build_model(doc)
    request = nm.ask(model, "static")
    result = frontend.run(request, workers=1, evidence=True)
    assert result.studies[0].delivered.tolist() == [[22, 23]]
    assert nm.attach(model, request, result).verdict == "held"


_WAYS = [
    ("X-pz", "X", "pz", 60, 1),
    ("Y-qc", "Y", "qc", 60, 1),
    ("pzm", "pz", "pm", 60, 5),
    ("pcm", "pc", "pm", 60, 5),
    ("pnb", "pn", "pb", 60, 1),
    ("pnd", "pn", "pd", 60, 1),
    ("pb-qa", "pb", "qa", 60, 1),
    ("pd-X2", "pd", "X2", 60, 1),
    ("qam", "qa", "qm", 60, 5),
    ("qcm", "qc", "qm", 60, 5),
    ("qnb", "qn", "qb", 60, 1),
    ("qnd", "qn", "qd", 60, 1),
    ("qb-Y2", "qb", "Y2", 60, 1),
    ("qd-pc", "qd", "pc", 60, 1),
]


def _narrow(rates, middle, around):
    """Two ASes that each demand crosses, `u` from p to q and `v` from q to p.

    Both have one short way through the middle and one long way around it for each.
    """
    doc = _crossing(
        [
            *_WAYS,
            ("pmn", "pm", "pn", middle[0], 1),
            ("qmn", "qm", "qn", middle[1], 1),
            ("pzb", "pz", "pb", around[0], 10),
            ("pcd", "pc", "pd", around[1], 10),
            ("qab", "qa", "qb", around[2], 10),
            ("qcd", "qc", "qd", around[3], 10),
        ],
        rates,
    )
    nodes = doc["network"]["nodes"]
    nodes["pz"] = nodes.pop("pa")
    doc["domains"]["wan"]["controller_period"] = 30000
    return doc


_NARROW = [
    ((15, 15), (19, 20), (9, 9, 8, 8), {(13, 6), (7, 13)}),
    ((14, 16), (22, 23), (10, 10, 11, 12), {(12, 10), (9, 14)}),
]


@pytest.mark.parametrize("lasting", [False, True])
@pytest.mark.parametrize(("rates", "middle", "around", "ends"), _NARROW)
def test_no_answer_where_the_outcome_depends_on_earlier_failures(
    rates, middle, around, ends, lasting
):
    doc = _narrow(rates, middle, around)
    first, second = {"links": "pmn"}, {"links": "qmn"}
    outages = []
    if lasting:
        # Two more links fail for good, and meanwhile ways around the middle too.
        for name in "pq":
            link = {"ends": [f"{name}m", f"{name}n"], "capacity": 30, "metric": 2}
            doc["network"]["links"][f"extra-{name}"] = link
        doc["domains"] |= {
            "p-around": {"failure": {}, "links": ["pzb", "pcd"]},
            "q-around": {"failure": {}, "links": ["qab", "qcd"]},
            "both": {"failure": {}, "links": ["extra-p", "extra-q"]},
        }
        doc["failures"] = {
            "p-ways": {"domains": "p-around"},
            "q-ways": {"domains": "q-around"},
            "cut": {"domains": "both"},
        }
        outages = [{"failures": "cut", "start": 1}]
        doc["questions"]["static"]["failures"] = "cut"
    doc["failures"] |= {"first": first, "second": second}
    # The same network remains in the end. Only the earlier failures differ.
    timed = {"type": "loss_over_time", "demands": "**", "horizon": 600000}
    histories = (
        [["second", "p-ways"], ["first", "q-ways"]]
        if lasting
        else [["first"], ["second"]]
    )
    for number, names in enumerate(histories):
        repaired = [{"failures": name, "start": 1, "end": 175000} for name in names]
        doc["questions"][f"timed{number}"] = timed | {"outages": outages + repaired}
    doc["questions"]["scale"] = {
        "type": "max_scale",
        "demands": "**",
        "resolution": 1,
        "up_to": 1,
    }
    model = nm.build_model(doc)
    settled = set()
    for number in range(2):
        *_, (leaves, _) = _runs(model, f"timed{number}")
        settled.add(tuple(leaves[i, 0, "delivered"] for i in range(2)))
    assert settled == ends

    message = r"what the LSPs of wan/m lose in AS 10, 20 can come back"
    for question in "static", "scale":
        request = nm.ask(model, question)
        result = frontend.run(request, workers=1, evidence=True)
        with pytest.raises(nm.BoundRefused, match=message):
            nm.attach(model, request, result)
        assert set(result.studies[0].status) == {"failed"}


def test_two_parts_with_one_as_number_can_change_the_losses_of_each_other():
    (rates, middle, around, ends), *_ = _NARROW
    doc = _narrow(rates, middle, around)
    nodes, links = doc["network"]["nodes"], doc["network"]["links"]
    # A router of another AS stands between p and q on both ways.
    for name, asn, (a, b) in (
        ("pb-qa", 30, "pb qa".split()),
        ("qd-pc", 40, "qd pc".split()),
    ):
        link, between = links.pop(name), f"M{asn}"
        nodes[between] = {"asn": asn}
        links[f"{name}-in"] = link | {"ends": [a, between]}
        links[f"{name}-out"] = link | {"ends": [between, b]}
    for node in nodes.values():
        if node["asn"] in (10, 20):
            node |= {"asn": 10, "allowas_in": 1}
    doc["failures"] = {"first": {"links": "pmn"}, "second": {"links": "qmn"}}
    timed = {"type": "loss_over_time", "demands": "**", "horizon": 600000}
    for name in "first", "second":
        outage = {"failures": name, "start": 1, "end": 175000}
        doc["questions"][name] = timed | {"outages": [outage]}
    model = nm.build_model(doc)
    settled = set()
    for name in "first", "second":
        *_, (leaves, _) = _runs(model, name)
        settled.add(tuple(leaves[i, 0, "delivered"] for i in range(2)))
    assert settled == ends
    request = nm.ask(model, "static")
    result = frontend.run(request, workers=1, evidence=True)
    with pytest.raises(nm.BoundRefused, match="lose in AS 10 at pb, 10 at qa can come"):
        nm.attach(model, request, result)


@pytest.mark.parametrize("export", ["all", "own"])
def test_planes_joined_only_by_a_site_have_an_answer_if_it_carries_no_transit(export):
    doc = _planes()
    # Plane 0 has lost B, plane 1 has lost A and plane 2 is down.
    links = {link: {"links": link} for link in ("b0", "a1")}
    plane = {router: {"nodes": router} for router in ("a2", "b2", "c2")}
    together = {"weight": 1, "failures": [*links, *plane]}
    doc["failures"] = {**links, **plane, "out": {"modes": [together]}}
    doc["demands"]["back"] = {
        "source": "B",
        "destination": "A",
        "rate": 48,
        "priority": 2,
    }
    doc["domains"]["wan"]["meshes"]["low"]["demands"] = ["low", "back"]
    doc["rules"].append({"nodes": ["A", "B", "C"], "set": {"ebgp_export": export}})
    model = nm.build_model(doc)
    if export == "all":
        # Traffic crosses planes 0 and 1 through C, each way in another order.
        request = nm.ask(model, "static")
        result = frontend.run(request, workers=1, evidence=True)
        assert result.studies[0].status == ("ok", "failed")
        return
    study = _result(model)
    assert study.status == ("ok", "ok")
    assert study.delivered[1].tolist() == [0, 0, 0, 0]
    assert study.leaf_amounts["lost_path"][1].tolist() == [24, 36, 48, 48]
    assert [_settled(study, i) for i in range(2)] == list(_runs(model))


def test_the_outcome_is_known_where_no_loss_comes_back():
    (rates, middle, around, _), *_ = _NARROW
    doc = _narrow(rates, middle, around)
    # Only one demand is left once the other cannot reach its destination.
    doc["failures"]["one-way"] = {"links": "pd-X2"}
    doc["questions"]["static"] |= {"failures": "one-way"}
    del doc["questions"]["static"]["max_loss"]
    study = _result(nm.build_model(doc))
    assert study.status == ("failed", "ok")
    assert study.delivered[1].tolist() == [15, 0]
    # The middle of each AS, and any way around it, has room for all 8 units.
    doc["demands"]["u"]["rate"] = doc["demands"]["v"]["rate"] = 4
    model = nm.build_model(doc)
    assert _result(model).delivered.tolist() == [[4, 4], [4, 0]]
    # An older demand in the opposite order does not depend on the younger one.
    doc["demands"]["u"]["rate"] = 15
    doc["demands"]["v"] |= {"rate": 15, "priority": 1}
    meshes = doc["domains"]["wan"]["meshes"]
    meshes["m"]["demands"] = ["u"]
    meshes["younger"] = meshes["m"] | {"demands": ["v"]}
    del doc["questions"]["static"]["failures"]
    doc["questions"]["timed"] = {
        "type": "loss_over_time",
        "demands": "**",
        "horizon": 100000,
    }
    model = nm.build_model(doc)
    assert [_settled(_result(model), 0)] == list(_runs(model))


def test_lsps_of_several_heads_share_a_full_link_as_in_the_simulator():
    """LSPs of r3 and r4 with the same number meet before two full links."""
    ring = [(20, 2), (20, 2), (10, 2), (19, 1), (17, 2)]
    doc = _network(
        {"A": 1, "B": 2, **{f"r{i}": 10 for i in range(5)}},
        [
            *(
                (f"i{i}", f"r{i}", f"r{(i + 1) % 5}", capacity, metric)
                for i, (capacity, metric) in enumerate(ring)
            ),
            ("a0", "A", "r0", 41, 1),
            ("a1", "A", "r4", 19, 1),
            ("a2", "A", "r3", 34, 1),
            ("b0", "B", "r2", 60, 1),
            ("b1", "B", "r1", 60, 1),
        ],
        [("one", "A", "B", 59, 0)],
        [("m", "one", 16)],
    )
    doc["questions"]["timed"] = {
        "type": "loss_over_time",
        "demands": "**",
        "horizon": 60000,
    }
    model = nm.build_model(doc)
    assert [_settled(_result(model), 0)] == list(_runs(model))


def test_a_local_and_a_transit_lsp_share_the_suffix_separately():
    doc = _network(
        dict(A=1, B=2, **{f"r{i}": 10 for i in range(6)}),
        [
            ("i0", "r0", "r1", 9, 1),
            ("i1", "r1", "r2", 10, 1),
            ("i2", "r2", "r3", 19, 1),
            ("i3", "r3", "r4", 15, 3),
            ("i4", "r4", "r5", 13, 3),
            ("i5", "r5", "r0", 19, 1),
            ("a0", "A", "r3", 48, 1),
            ("a1", "A", "r1", 15, 1),
            ("a2", "A", "r5", 58, 1),
            ("b0", "B", "r0", 60, 1),
            ("b1", "B", "r4", 60, 1),
        ],
        [(f"d{i}", "A", "B", rate, i) for i, rate in enumerate([48, 26, 24])],
        [(f"m{i}", [f"d{i}"], count) for i, count in enumerate([16, 16, 4])],
    )
    assert _result(nm.build_model(doc)).delivered.tolist() == [[35, 0, 0]]


def test_a_cost_change_can_move_the_selected_exit_between_live_sessions():
    doc = _planes()
    links = doc["network"]["links"]
    links["second"] = dict(ends=["B", "c0"], capacity=100)
    links["ac0"]["metric"] = 20
    # Loss of the direct internal edge changes the nearest egress.
    # All iBGP and eBGP sessions stay up.
    doc["failures"]["out"] = dict(links="ab0", effect="down")
    model = nm.build_model(doc)
    study = _result(model)
    second = model.links.addresses.index("second")
    # The way inside plane 0 to its other exit has a capacity of 20.
    assert study.from_b[:, second].tolist() == [0, 20]


def test_two_meshes_after_a_cut_match_the_converged_agent():
    doc = _network(
        {
            **{f"p{p}r{i}": 100 + p for p in (0, 1) for i in range(3 + p)},
            "zSa": 650711,
            "zSm": 650632,
            "zSz": 650810,
        },
        [
            ("p1Sm1", "zSm", "p1r0", 88, 1),
            ("p0Sz0", "zSz", "p0r2", 78, 1),
            ("p1Sz0", "zSz", "p1r3", 54, 1),
            ("p1i3", "p1r3", "p1r0", 13, 2),
            ("p1Sz1", "zSz", "p1r0", 73, 1),
            ("p1x", "p1r0", "p1r2", 25, 3),
            ("p0i1", "p0r1", "p0r2", 13, 5),
            ("p1Sa0", "zSa", "p1r2", 66, 1),
            ("p0i0", "p0r0", "p0r1", 21, 5),
            ("p0Sa0", "zSa", "p0r1", 31, 1),
            ("p0i2", "p0r2", "p0r0", 38, 2),
            ("p0Sa1", "zSa", "p0r2", 72, 1),
            ("p1i2", "p1r2", "p1r3", 49, 5),
            ("p1Sm0", "zSm", "p1r0", 62, 1),
            ("p0Sz1", "zSz", "p0r2", 50, 1),
            ("p0Sm1", "zSm", "p0r0", 84, 1),
            ("p1i0", "p1r0", "p1r1", 33, 5),
            ("p1i1", "p1r1", "p1r2", 8, 2),
            ("p0Sm0", "zSm", "p0r2", 34, 1),
        ],
        [
            ("d0", "zSz", "zSm", 39, 1),
            ("d1", "zSa", "zSm", 89, 0),
            ("d2", "zSa", "zSz", 10, 0),
            ("d3", "zSa", "zSz", 63, 0),
        ],
        [("m0", ["d1", "d2", "d3"], 16), ("m1", ["d0"], 16)],
    )
    doc["domains"]["wan"]["forwarding"]["igp"] = "open_r"
    doc["failures"]["cut"] = dict(links="p1Sa0", effect="down")
    doc["questions"]["static"].update(failures="cut", max_loss=93)
    doc["questions"]["timed"] = dict(
        type="loss_over_time", demands="**", failures="cut", horizon=240000
    )
    model = nm.build_model(doc)
    request = nm.ask(model, "static")
    result = frontend.run(request, workers=1, evidence=True)
    assert nm.attach(model, request, result).verdict == "violated"
    assert [_settled(_result(model), case) for case in (0, 1)] == list(_runs(model))
    assert result.studies[0].leaf_amounts["delivered"][1].tolist() == [43, 5, 40, 19]


def _random_ring(rng):
    """An AS whose routers form a ring. Every site sends to the next but one, so that
    full links can lose traffic for each other, and older demands may have no mesh."""
    n = rng.choice([4, 5])
    nodes = {f"r{i}": 10 for i in range(n)} | {f"S{i}": 100 + i for i in range(n)}
    links = [
        row
        for i in range(n)
        for row in (
            (f"i{i}", f"r{i}", f"r{(i + 1) % n}", rng.randrange(5, 25), 1),
            (f"s{i}", f"S{i}", f"r{i}", 100, 1),
        )
    ]
    rng.shuffle(links)
    flows, groups = [], {}
    for i in range(n):
        name, priority = f"d{rng.randrange(100)}x{i}", int(rng.random() < 0.3)
        rate = rng.randrange(8, 40)
        flows.append((name, f"S{i}", f"S{(i + 2) % n}", rate, priority))
        if rng.random() < 0.7:
            groups.setdefault(priority, []).append(name)
    meshes = [(f"m{p}", names, rng.choice([1, 2, 5])) for p, names in groups.items()]
    return _network(nodes, links, flows, meshes)


@pytest.mark.timeout(120)
def test_random_rings_settle_as_in_the_simulator():
    rng, settled = random.Random(7), 0
    for _ in range(60):
        doc = _random_ring(rng)
        doc["questions"]["timed"] = dict(
            type="loss_over_time", demands="**", horizon=120000
        )
        model = nm.build_model(doc)
        study = _result(model)
        if study.status != ("ok",):
            assert "did not settle" in study.case_outputs.failures[0].message
            continue
        (run,) = _runs(model)
        assert _settled(study, 0) == run
        settled += 1
    assert settled > 50


@pytest.mark.parametrize(("effect", "lost"), [("down", 0), ("drop", 1)])
def test_a_router_without_links_fails(effect, lost):
    """Nobody asks a router that is down for its traffic, but one that drops still loses it."""
    doc = {
        "units": {"resolution": 1},
        "network": {"nodes": {"a": {"asn": 1}, "b": {"asn": 1}}, "links": {}},
        "domains": {
            "net": {
                "nodes": "**",
                "forwarding": {
                    "routing": "bgp",
                    "igp": "shortest_paths",
                    "admission": "none",
                },
            }
        },
        "demands": {"d": {"source": "a", "destination": "b", "rate": 1}},
        "failures": {"f": {"nodes": "b", "effect": effect}},
        "questions": {"q": {"type": "placement", "demands": "d", "failures": "f"}},
    }
    model = nm.build_model(doc)
    request = nm.ask(model, "q")
    answer = nm.attach(model, request, frontend.run(request, workers=1))
    assert [answer.studies[0].value("lost_path", case) for case in (0, 1)] == [
        [1],
        [lost],
    ]


def _family(planes, rate=160, cap=100):
    """Sites S and T, and U with one door, over planes that are an AS each."""
    nodes = {"S": {"asn": 65101}, "T": {"asn": 65102}, "U": {"asn": 65103}}
    links = {}
    for p in range(1, planes + 1):
        for end in "stu":
            nodes[f"p{p}{end}"] = {"asn": 65000 + p}
            links[f"{end}{p}"] = {
                "ends": [end.upper(), f"p{p}{end}"],
                "capacity": 1000,
            }
        for pair in ("st", "su", "ut"):
            links[f"{pair}{p}"] = {
                "ends": [f"p{p}{end}" for end in pair],
                "capacity": cap,
                "metric": 1 if pair == "st" else 10,
            }
    doc = _planes("open_r")
    doc["network"] = {"nodes": nodes, "links": links}
    wan = doc["domains"]["wan"]
    wan["meshes"] = {"te": {**wan["meshes"]["high"], "demands": "**", "count": 16}}
    wan["drain"] = {"soft": {"as_path_prepend": 2, "metric": 1000}}
    doc["domains"]["one"] = {"nodes": ["p1s", "p1t", "p1u"], "failure": {}}
    doc["demands"] = {
        f"{a}{b}": {"source": a, "destination": b, "rate": rate, "priority": 0}
        for a, b in ("ST", "TS", "UT")
    }
    doc["demands"]["UT"]["rate"] = 7 * planes + 1
    del doc["failures"]["out"]
    for question in doc["questions"].values():
        question.pop("failures", None)
    return doc


@pytest.mark.parametrize(("rate", "status"), [(100, "ok"), (101, "failed")])
def test_opposite_demands_over_two_planes_do_not_share_a_direction(rate, status):
    # Plane 1 has lost T and plane 2 has lost S, so both demands cross both planes
    # through U, in opposite order.
    doc = _family(2, rate)
    del doc["demands"]["UT"]
    cut = ["t1", "s2"]
    doc["failures"] = {link: {"links": link} for link in cut}
    doc["failures"]["out"] = {"modes": [{"weight": 1, "failures": cut}]}
    for question in "static", "timed":
        doc["questions"][question]["failures"] = "out"
    # Over time the change itself passes a loop, which the simulator refuses. So
    # both links are down from the start of the run, before the traffic moves.
    model = nm.build_model(doc)
    request = nm.ask(model, "static")
    result = frontend.run(request, workers=1, evidence=True)
    assert result.studies[0].status == ("ok", status)
    if status == "failed":
        return
    study = _result(model)
    assert study.delivered.tolist() == [[100, 100], [100, 100]]
    for link in cut:
        del doc["network"]["links"][link]
    for question in "static", "timed":
        del doc["questions"][question]["failures"]
    doc["failures"] = {}
    model = nm.build_model(doc)
    assert [_settled(_result(model), 0)] == list(_runs(model))


def _part(rng):
    """The number of routers and the links of a connected part of an AS."""
    size = rng.randint(2, 6)
    ends = [(rng.randrange(i), i) for i in range(1, size)]
    ends += [tuple(rng.sample(range(size), 2)) for _ in range(rng.randint(0, 5))]
    layout = tuple(
        (a, b, *rng.choices((1, 1, 2, 5), k=2), *rng.choices((4, 9, 20), k=2))
        for a, b in ends
    )
    return size, layout


def test_paths_between_two_routers_use_only_the_directions_of_their_blocks():
    rng = random.Random(3)
    for _ in range(200):
        size, layout = _part(rng)
        # No direction has room, so an LSP can be on any path.
        full = tuple((*link[:4], 1, 1) for link in layout)
        part = Part(_bgp._igp, size, full)
        steps = [(a, b) for x, y, *_ in full for a, b in ((x, y), (y, x))]

        def walk(path, tail, found, steps=steps):
            if path[-1] == tail:
                found.update(itertools.pairwise(path))
                return
            for a, b in steps:
                if a == path[-1] and b not in path:
                    walk([*path, b], tail, found)

        for head, tail in itertools.permutations(range(size), 2):
            found = set()
            walk([head], tail, found)
            pair = {(head, tail): 2}
            _, closed, used = part.fill([0] * len(steps), pair)
            allowed = {steps[i] for i in used[0].nonzero()[0]}
            assert found <= allowed
            assert {frozenset(e) for e in found} == {frozenset(e) for e in allowed}
            assert closed.tolist() == used[0].tolist()


def test_lsps_keep_to_the_directions_that_the_most_traffic_leaves_them():
    """This must hold for any part of the traffic, and for any LSPs laid before."""
    rng = random.Random(4)
    seen = {"open": 0, "detour": 0, "any path": 0}
    for _ in range(300):
        size, layout = _part(rng)
        part = Part(_bgp._igp, size, layout)
        ends = list(itertools.permutations(range(size), 2))
        ends = rng.sample(ends, min(len(ends), rng.randint(1, 6)))
        units = [rng.randint(1, 9) for _ in ends]
        older = [rng.choice((0, 0, 3)) for _ in part.edges]
        pairs = dict(zip(ends, units, strict=True))
        most, closed, used = part.fill(older, pairs)
        assert most.tolist() == [
            sum(n for n, row in zip(units, used, strict=True) if row[i])
            for i in range(len(older))
        ]
        meshes = {
            name: (Mesh(name, count, CentralizedTE("optimized"), admission="none"), 1)
            for name, count in (("one", 1), ("three", 3))
        }
        for mesh, _ in itertools.product(meshes, range(4)):
            offers = [rng.randint(0, n) for n in units]
            loads = tuple(
                ((i // 2, layout[i // 2][i % 2]), ((0, rng.randint(1, n)),))
                for i, n in enumerate(older)
                if n
            )
            groups = _bgp._controller(
                None,
                meshes,
                size,
                layout,
                tuple((mesh, *pair, n) for pair, n in zip(ends, offers, strict=True)),
                loads,
            )
            for paths, (head, _), allowed in zip(groups, ends, used, strict=True):
                for path in paths:
                    node = head
                    for link in path:
                        a, b, *_ = layout[link]
                        assert allowed[2 * link + (node == b)]
                        node = b if node == a else a
        everywhere = part.fill([99] * len(older), pairs)[2]
        seen["open"] += not closed.any()
        seen["detour"] += bool(closed.any() and (used < everywhere).any())
        seen["any path"] += bool((used == everywhere).all())
    assert min(seen.values()) > 20, seen


def _both_ways(inner, flows):
    """Two ASes of routers a, b and c, and heads that program new LSPs at different speed.

    For a while both demands from outside are cut off, so the first LSPs after that are
    laid for less than the traffic that comes.
    """
    links = [
        (n + name, n + a, n + b, *rest) for n in "pq" for name, a, b, *rest in inner
    ]
    doc = _network(
        {a + b: n for a, n in (("p", 10), ("q", 20)) for b in "abc"}
        | {"X": 901, "X2": 902, "Y": 903, "Y2": 904},
        links,
        [("u", "X", "Y2", 6, 0), ("v", "Y", "X2", 6, 0), *flows],
        [("m", ["u", "v", *(name for name, *_ in flows)], 1)],
    )
    for name, node in doc["network"]["nodes"].items():
        node["fib_update_time"] = 120 if name.endswith("a") else 2
    doc["rules"][0]["set"].pop("fib_update_time")
    doc["domains"]["wan"] |= {"controller_delay": 5, "controller_period": 100}
    doc["failures"] = {"cut": {"links": ["X-in", "Y-in"], "any": "all"}}
    doc["questions"]["timed"] = {
        "type": "loss_over_time",
        "demands": "**",
        "horizon": 8000,
        "outages": [{"failures": "cut", "start": 250, "end": 600}],
    }
    return doc


def _doors(doc, doors):
    for name, a, b in doors:
        doc["network"]["links"][name] = {"ends": [a, b], "capacity": 60, "metric": 1}
    return nm.build_model(doc)


def test_a_ring_with_room_for_the_direct_paths_loses_nothing():
    # Every direction of a ring could carry both demands, which is more than it
    # holds. But the direct paths have room for them, so no LSP takes the way around.
    model = _doors(
        _both_ways(
            [("ab", "a", "b", 10, 1), ("cb", "c", "b", 10, 1), ("ac", "a", "c", 10, 5)],
            [],
        ),
        [
            ("X-in", "X", "pa"),
            ("U-pq", "pb", "qa"),
            ("Y2-out", "qb", "Y2"),
            ("Y-in", "Y", "qc"),
            ("V-qp", "qb", "pc"),
            ("X2-out", "pb", "X2"),
        ],
    )
    study = _result(model)
    assert study.delivered.tolist() == [[6, 6]]
    assert [_settled(study, 0)] == list(_runs(model))


def test_one_state_at_rest_over_parallel_links_is_no_answer():
    # With all traffic both LSPs of an AS have a link of their own. But the plans swap
    # these links as long as less comes from the other AS, and until the slower head
    # follows, both LSPs share a link and lose traffic, so less comes again.
    model = _doors(
        _both_ways(
            [
                ("ab", "a", "b", 60, 4),
                ("one", "b", "c", 6, 1),
                ("two", "b", "c", 14, 1),
            ],
            [("a", "pa", "pc", 1, 0), ("b", "qa", "qc", 1, 0)],
        ),
        [
            ("X-in", "X", "pb"),
            ("U-pq", "pc", "qa"),
            ("Y2-out", "qc", "Y2"),
            ("Y-in", "Y", "qb"),
            ("V-qp", "qc", "pa"),
            ("X2-out", "pc", "X2"),
        ],
    )
    request = nm.ask(model, "timed")
    answer = sim.run(
        request,
        controller=lambda read: frontend.place_tunnels(
            request, read.topology, read.offers
        ),
        outputs=sim.Outputs(delivery=True),
    )
    nm.attach(model, request, answer)
    (run,) = answer.studies[0].runs
    rows = [
        (rates["interval"][0], rates["delivered"])
        for rates in run.delivery
        if rates["leaf"]["demand"] == "u" and rates["interval"][0] > 4000
    ]
    assert len(rows) > 20 and len({delivered for _, delivered in rows}) > 1, rows
    request = nm.ask(model, "static")
    result = frontend.run(request, workers=1, evidence=True)
    with pytest.raises(nm.BoundRefused, match="can depend on what happened before"):
        nm.attach(model, request, result)


_EVENTS = {
    "plane": {"domains": "one"},
    "router": {"nodes": "p1s"},
    "link with a detour": {"links": "st1"},
    "border link": {"links": "s1"},
    "one direction silent": {"links": "st1", "from": "p1s", "effect": "drop"},
    "site": {"nodes": "S"},
}


@pytest.mark.parametrize("planes", [2, 8])
@pytest.mark.parametrize("event", _EVENTS)
def test_planes_after_an_event_settle_as_in_the_simulator(planes, event):
    doc = _family(planes, rate=80 * planes)
    doc["failures"]["out"] = {"effect": "down", **_EVENTS[event]}
    for question in ("static", "timed"):
        doc["questions"][question]["failures"] = "out"
    model = nm.build_model(doc)
    study = _result(model)
    assert study.status == ("ok", "ok")
    assert [_settled(study, case) for case in (0, 1)] == list(_runs(model))
    assert study.excused[1].any() == (event == "site")


@pytest.mark.parametrize("planes", [2, 8])
@pytest.mark.parametrize(
    "element", [{"domains": "one"}, {"nodes": "p1s"}, {"links": "s1"}]
)
def test_a_drain_under_a_mesh_settles_as_in_the_simulator(planes, element):
    """The drained element repeats its AS number, so BGP and then the controller avoid it."""
    doc = _family(planes, rate=80 * planes)
    doc["maintenance"] = {
        "work": {"select": element, "phases": [{"drain": "soft"}], "duration": 60000}
    }
    doc["questions"]["timed"]["maintenance"] = ["work"]
    doc["questions"]["static"]["maintenance"] = {"work": {"any": 1}}
    model = nm.build_model(doc)
    request = nm.ask(model, "static")
    answer = frontend.run(
        request,
        workers=1,
        outputs=ng.Outputs(loads=True, edge_flows=True),
        evidence=True,
    )
    nm.attach(model, request, answer)
    (drained,) = (
        study
        for study in answer.studies
        if request.states[study.state].as_path_prepend
        or request.states[study.state].link_as_path_prepend
    )
    (run,) = _runs(model)
    assert _settled(drained, 0) == run


def test_a_plane_down_leaves_its_share_to_the_other_planes():
    doc = _family(2)
    doc["demands"] = {"ST": doc["demands"]["ST"]}
    for link in ("su1", "su2", "ut1", "ut2"):
        del doc["network"]["links"][link]
    doc["failures"]["out"] = {"domains": "one", "effect": "down"}
    doc["questions"]["static"]["failures"] = doc["questions"]["scale"]["failures"] = (
        "out"
    )
    doc["questions"]["scale"]["resolution"] = 0.125
    model = nm.build_model(doc)
    study = _result(model)
    ends = [model.links.addresses.index(f"s{p}") for p in (1, 2)]
    assert study.from_a[:, ends].tolist() == [[80, 80], [0, 160]]
    amounts = {
        name: study.leaf_amounts[name][:, 0].tolist() for name in study.leaf_amounts
    }
    assert amounts["delivered"] == [160, 100] and amounts["lost_capacity"] == [0, 60]
    assert amounts["excused"] == [0, 0]
    # 200 of 160 without the failure, and 100 of 160 with it.
    assert _result(model, "scale").scale == (1.25, 0.625)


@pytest.mark.parametrize("node", ["p1t", "T"])
def test_a_router_that_drops_silently_keeps_its_share_of_the_traffic(node):
    """A static answer gives the links of such a router no capacity, so it shows no load on the way into it."""
    doc = _family(2)
    doc["failures"]["out"] = {"nodes": node, "effect": "drop"}
    for question in ("static", "timed"):
        doc["questions"][question]["failures"] = "out"
    model = nm.build_model(doc)
    network = nm.ask(model, "static").network
    (leaves, loads), (_, (timed, arriving)) = _settled(_result(model), 1), _runs(model)

    def readings(rows):
        lost = {}
        for (*leaf, name), units in rows.items():
            key = *leaf, "lost" if name in _CAUSES else name
            lost[key] = lost.get(key, 0) + units
        return lost

    assert readings(leaves) == readings(timed)
    seen = 0
    for i, link in enumerate(model.links.addresses):
        pair = [model.nodes.addresses[ends[i]] for ends in (network.a, network.b)]
        for side, load in enumerate(loads[2 * i : 2 * i + 2]):
            if pair[1 - side] == node:
                seen += arriving[2 * i + side]
                assert load == 0, link
            else:
                assert load == arriving[2 * i + side], link
    assert seen
