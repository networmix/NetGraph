"""What routers announce to other ASes and accept from them, settled and over time."""

import random

import netlab_model as nm
import pytest

from ngraph import frontend
from ngraph.frontend import _refused_routes
from tests.frontend.test_bgp import _result, _runs, _settled

PLANES, SITES = (65001, 65002), (65101, 65102, 65103)
ONE_PLANE, ONE_SITE = (65001, 65001), (65100, 65100, 65100)
FACTS = {
    "detection_time": 20,
    "fib_update_time": 50,
    "local_repair": True,
    "switchover": False,
}


def _domain(meshes, igp="open_r", multipath=True, copies=2):
    return {
        "nodes": "**",
        "spf_delay": 10,
        "decision_delay": 10,
        "controller_delay": 1000,
        "forwarding": {
            "routing": "bgp",
            "igp": igp,
            "multipath": multipath,
            "admission": "none",
        },
        "drain": {"soft": {"metric": 1000, "as_path_prepend": copies}},
    } | ({"meshes": meshes} if meshes else {})


def _mesh(demands, count):
    return {
        "demands": demands,
        "count": count,
        "routing": "centralized_te",
        "admission": "none",
    }


def _document(planes, sites, export, accepted, meshed):
    """Two planes that join sites S, T and X. One way from S to T is through X."""
    nodes = {
        name: {"asn": asn, "ebgp_export": export}
        for name, asn in zip("STX", sites, strict=True)
    }
    links = {}
    for plane, asn in enumerate(planes, 1):
        for name in "STX":
            router = f"p{plane}{name}"
            nodes[router] = {"asn": asn}
            links[f"enter-{router}"] = {"ends": [name, router], "capacity": 400}
        for a, b in ("ST", "SX", "XT"):
            ends = [f"p{plane}{a}", f"p{plane}{b}"]
            links["-".join(ends)] = {"ends": ends, "capacity": 100}
    first = [f"p1{name}" for name in "STX"]
    both = {"any": 2, "links": ["enter-p1T", "enter-p2S"], "effect": "down"}
    drained = {"phases": [{"drain": "soft"}], "duration": 500000, "order": []}
    timed = {"type": "loss_over_time", "demands": "**", "horizon": 120000}
    static = {"type": "placement", "demands": "**"}
    questions = {}
    for name in "plane", "crossed":
        questions[f"{name}-static"] = static | {"failures": name}
        questions[f"{name}-timed"] = timed | {"failures": name}
    for name in "plane", "site":
        work = f"{name}-work"
        questions[f"{work}-static"] = static | {"maintenance": {work: {"any": 1}}}
        questions[f"{work}-timed"] = timed | {"maintenance": [work]}
    return {
        "units": {"rate": "Gb/s", "time": "ms", "resolution": 1},
        "network": {"nodes": nodes, "links": links},
        "rules": [
            {"nodes": "**", "set": FACTS},
            {"links": "**", "set": {"delay": 1}},
            *(
                {"nodes": "**", "match": {"asn": asn}, "set": {"allowas_in": times}}
                for asn, times in accepted.items()
            ),
        ],
        "domains": {
            "wan": _domain({"te": _mesh("**", 4)} if meshed else None),
            "one": {"nodes": first, "failure": {}},
        },
        "demands": {"d": {"source": "S", "destination": "T", "rate": 80}},
        "failures": {"plane": {"domains": "one", "effect": "down"}, "crossed": both},
        "maintenance": {
            "plane-work": drained | {"select": {"domains": "one"}},
            "site-work": drained | {"select": {"nodes": "T"}},
        },
        "questions": questions,
    }


# The AS numbers of the planes and of the sites, what the sites announce, how often the
# routers of an AS accept their own number, and what is delivered of 80: with plane 1
# down, with only the way through X left, with plane 1 drained and with T drained.
MATRIX = {
    "apart": (PLANES, SITES, "all", {}, (80, 80, 80, 80)),
    "apart, own": (PLANES, SITES, "own", {}, (80, 0, 80, 80)),
    "one plane AS": (ONE_PLANE, SITES, "all", {}, (80, 0, 80, 80)),
    "one plane AS, 1": (ONE_PLANE, SITES, "all", {65001: 1}, (80, 80, 80, 80)),
    "one plane AS, 1, own": (ONE_PLANE, SITES, "own", {65001: 1}, (80, 0, 80, 80)),
    "one site AS": (PLANES, ONE_SITE, "all", {}, (0, 0, 0, 0)),
    # The drain of T puts its number into the path three times.
    "one site AS, 1": (PLANES, ONE_SITE, "all", {65100: 1}, (80, 0, 80, 0)),
    "one site AS, 2": (PLANES, ONE_SITE, "all", {65100: 2}, (80, 80, 80, 0)),
    "one site AS, 3": (PLANES, ONE_SITE, "all", {65100: 3}, (80, 80, 80, 80)),
    "one site AS, 3, own": (PLANES, ONE_SITE, "own", {65100: 3}, (80, 0, 80, 80)),
    "one AS each, 1": (ONE_PLANE, ONE_SITE, "all", {65100: 1}, (80, 0, 80, 0)),
    "one AS each, 2 and 1": (
        ONE_PLANE,
        ONE_SITE,
        "all",
        {65100: 2, 65001: 1},
        (80, 80, 80, 0),
    ),
}


@pytest.mark.parametrize("meshed", [False, True])
@pytest.mark.parametrize("name", MATRIX)
def test_numbers_and_policies_decide_the_ways_between_planes(name, meshed):
    *facts, expected = MATRIX[name]
    model = nm.build_model(_document(*facts, meshed))
    found = []
    for state in "plane", "crossed", "plane-work", "site-work":
        study = _result(model, f"{state}-static")
        last = len(study.status) - 1
        assert study.status[last] == "ok"
        *_, run = _runs(model, f"{state}-timed")
        assert _settled(study, last) == run
        found.append(int(study.delivered[last].sum()))
    assert tuple(found) == expected


def _split_plane(accepted, export="all", inside=200, meshed=False):
    """S-L-M-U-V-R-T, where L to R are one AS. U-V fails, and X joins U and V."""
    asn = dict.fromkeys("LMUVR", 65001) | {"S": 65101, "T": 65102, "X": 65103}
    nodes = {name: {"asn": number} for name, number in asn.items()}
    for name in "LMUVR":
        nodes[name]["allowas_in"] = accepted.get(name, 1)
    nodes["X"]["ebgp_export"] = export
    narrow = {"LM", "VR"}
    links = {
        pair: {"ends": list(pair), "capacity": inside if pair in narrow else 200}
        for pair in ("SL", "LM", "MU", "UV", "VR", "RT", "UX", "XV")
    }
    return {
        "units": {"rate": "Gb/s", "time": "ms", "resolution": 1},
        "network": {"nodes": nodes, "links": links},
        "rules": [
            {"nodes": "**", "set": FACTS},
            {"links": "**", "set": {"delay": 1}},
        ],
        "domains": {"wan": _domain({"te": _mesh("**", 4)} if meshed else None)},
        "demands": {"d": {"source": "S", "destination": "T", "rate": 80}},
        "failures": {"cut": {"links": "UV", "effect": "down"}},
        "questions": {
            "static": {"type": "placement", "demands": "**", "failures": "cut"},
            "timed": {
                "type": "loss_over_time",
                "demands": "**",
                "failures": "cut",
                "horizon": 120000,
            },
        },
    }


@pytest.mark.parametrize(
    ("facts", "routed", "meshed"),
    [
        ({"accepted": {}}, 80, 80),
        ({"accepted": dict.fromkeys("LMUVR", 0)}, 0, 0),
        ({"accepted": {}, "export": "own"}, 0, 0),
        # What V-R passes depends on what L-M passes, but not the other way round.
        ({"accepted": {}, "inside": 60}, 60, 60),
        # L hears the route of U over iBGP, and M between them refuses it. An LSP from
        # L to U passes M, where a packet without one is lost.
        ({"accepted": {"M": 0}}, 0, 80),
    ],
    ids=["1", "0", "own", "narrow", "0 at M"],
)
def test_a_split_as_is_joined_again_through_another(facts, routed, meshed):
    for mesh, expected in (False, routed), (True, meshed):
        model = nm.build_model(_split_plane(**facts, meshed=mesh))
        study = _result(model)
        assert study.status == ("ok", "ok")
        assert study.delivered.tolist() == [
            [min(80, facts.get("inside", 80))],
            [expected],
        ]
        assert [_settled(study, case) for case in (0, 1)] == list(_runs(model))


def test_routers_of_one_as_with_different_limits_can_send_traffic_round():
    """L accepts the short way over U, which K and M refuse, and M goes back over L to K."""
    document = _split_plane({"M": 0})
    network = document["network"]
    chain = {"A": 1, "B": 2, "C": 3}
    network["nodes"] |= {name: {"asn": number} for name, number in chain.items()}
    network["nodes"]["K"] = {"asn": 65001, "allowas_in": 0}
    for pair in "KL", "KA", "AB", "BC", "CT":
        network["links"][pair] = {"ends": list(pair), "capacity": 200}
    del network["links"]["UV"], document["failures"]
    for question in document["questions"].values():
        del question["failures"]
    model = nm.build_model(document)
    study = _result(model)
    assert study.status == ("failed",)
    assert (
        "the routers L, M send traffic for T round"
        in study.case_outputs.failures[0].message
    )
    ((leaves, _),) = _runs(model)
    assert (leaves[0, 0, "offered"], leaves[0, 0, "delivered"]) == (80, 0)
    network["nodes"]["K"]["allowas_in"] = network["nodes"]["M"]["allowas_in"] = 1
    model = nm.build_model(document)
    assert [_settled(_result(model), 0)] == list(_runs(model))


def test_a_route_refused_without_a_failure_is_named_once_for_each_cause():
    def routes(name, **facts):
        document = _document(*MATRIX[name][:-1], meshed=False)
        for node, fields in facts.items():
            document["network"]["nodes"][node] |= fields
        return frontend.refused_routes(nm.build_model(document))

    # In the crossed failure the check refuses routes too, but that is no slip.
    assert routes("one plane AS") == routes("one site AS, 3") == ()
    (route,) = routes("one site AS")
    assert (route.node, route.neighbour, route.destination) == ("S", "p1S", "T")
    assert (route.as_path, route.asn) == ((65001, 65100), 65100)
    assert (route.occurrences, route.allowas_in, route.others) == (1, 0, 0)
    assert route.state.tasks == ()
    (route,) = routes("one site AS, 2")
    assert route.as_path == (65001, 65100, 65100, 65100)
    assert (route.occurrences, route.allowas_in) == (3, 2)
    assert route.state.tasks == (("site-work", "nodes", "T"),)
    # A route that is not announced is not refused.
    assert routes("one site AS, 3", T={"asn": 65104, "ebgp_export": "own"}) == ()


def test_a_router_inside_an_as_is_named_where_the_traffic_ends():
    document = _split_plane({"M": 0})
    # The two halves of the AS are apart from the start.
    del document["network"]["links"]["UV"], document["failures"]
    for question in document["questions"].values():
        del question["failures"]
    document["demands"]["near"] = {"source": "S", "destination": "R", "rate": 1}
    (route,) = frontend.refused_routes(nm.build_model(document))
    assert (route.node, route.neighbour, route.destination) == ("M", "U", "T")
    assert (route.as_path, route.others) == ((65103, 65001, 65102), 1)
    document["domains"]["wan"]["meshes"] = {"te": _mesh("**", 1)}
    assert frontend.refused_routes(nm.build_model(document)) == ()


@pytest.mark.parametrize(("export", "names"), [("all", [("U", "X", "T")]), ("own", [])])
def test_a_source_that_hears_nothing_leads_to_the_router_that_refused(export, names):
    """U refuses the route of X, so neither L nor S hears one. With `own`, X sends none."""
    document = _split_plane(dict.fromkeys("LMUVR", 0), export)
    del document["network"]["links"]["UV"], document["failures"]
    for question in document["questions"].values():
        del question["failures"]
    model = nm.build_model(document)
    assert _result(model).lost_path.tolist() == [[80]]
    found = frontend.refused_routes(model)
    assert [(one.node, one.neighbour, one.destination) for one in found] == names


def _only(document, *names):
    """The document with some of its questions, and the routes that its check refuses."""
    kept = {name: document["questions"][name] for name in names}
    return frontend.refused_routes(nm.build_model(document | {"questions": kept}))


def test_a_work_of_a_question_about_time_is_read_like_one_of_a_placement():
    document = _document(*MATRIX["one site AS, 1"][:-1], meshed=False)
    # The sites reach each other until the drain of T makes its paths too long.
    assert _only(document, "plane-timed", "plane-work-timed") == ()
    (static,), (timed,) = (
        _only(document, f"site-work-{kind}") for kind in ("static", "timed")
    )
    assert timed == static
    assert (timed.node, timed.occurrences, timed.allowas_in) == ("S", 3, 1)
    assert timed.state.tasks == (("site-work", "nodes", "T"),)


@pytest.mark.parametrize("kind", ["static", "timed"])
def test_a_work_that_takes_a_link_down_can_divide_an_as(kind):
    """With U-V down, the way from S to T passes AS 65001 twice, which U refuses."""
    document = _split_plane({"U": 0})
    del document["failures"]
    phases = [{"drain": "soft"}, {"after": 5, "effect": "down"}]
    work = {"select": {"links": "UV"}, "phases": phases, "duration": 9, "order": []}
    document["maintenance"] = {"work": work}
    states = {"static": {"work": {"any": 1}}, "timed": ["work"]}
    for name, question in document["questions"].items():
        del question["failures"]
        question["maintenance"] = states[name]
    assert not nm.divided_systems(nm.build_model(document))
    (route,) = _only(document, kind)
    assert (route.node, route.neighbour, route.destination) == ("U", "X", "T")
    assert route.as_path == (65103, 65001, 65102)
    assert route.state.tasks[0][:3] == ("work", "links", "UV")


def _triangle(capacity, limit=0, meshed=False):
    """S and T are one AS, and P joins them beside their own link."""
    asn = {"S": 65100, "T": 65100, "P": 65001}
    nodes = {name: {"asn": number, "allowas_in": limit} for name, number in asn.items()}
    links = {pair: {"ends": list(pair), "capacity": 100} for pair in ("SP", "PT", "ST")}
    links["ST"]["capacity"] = capacity
    meshes = {"te": _mesh("**", 1)} if meshed else None
    return {
        "units": {"rate": "Gb/s", "time": "ms", "resolution": 1},
        "network": {"nodes": nodes, "links": links},
        "rules": [
            {"nodes": "**", "set": FACTS},
            {"links": "**", "set": {"delay": 1}},
        ],
        "domains": {"wan": _domain(meshes, igp="shortest_paths")},
        "demands": {"d": {"source": "S", "destination": "T", "rate": 8}},
        "questions": {
            "static": {"type": "placement", "demands": "d"},
            "timed": {"type": "loss_over_time", "demands": "d", "horizon": 90000},
        },
    }


@pytest.mark.parametrize("meshed", [False, True])
@pytest.mark.parametrize(
    ("capacity", "limit", "delivered"), [(100, 0, 8), (0, 0, 0), (0, 1, 8)]
)
def test_a_link_without_capacity_does_not_join_an_as(
    capacity, limit, delivered, meshed
):
    model = nm.build_model(_triangle(capacity, limit, meshed))
    study = _result(model)
    assert study.delivered.tolist() == [[delivered]]
    assert [_settled(study, 0)] == list(_runs(model))
    # The numbers, the plan and the routes agree about the parts of the AS.
    request = nm.ask(model, "static")
    s, t = (model.nodes.addresses.index(name) for name in "ST")
    routes = _refused_routes._Settled(
        _refused_routes.Wiring(request), nm.PlanState(), nm.CaseRows()
    ).routes
    whole = capacity > 0
    assert (request.bgp.part[s] == request.bgp.part[t]) == whole
    assert (t in routes.internal.get(s, {})) == whole
    assert nm.divided_systems(model) == (frozenset() if whole else {65100})
    found = [(one.node, one.as_path) for one in frontend.refused_routes(model)]
    assert found == ([] if delivered else [("S", (65001, 65100))])


@pytest.mark.parametrize(
    ("routers", "links", "demands", "meshed", "delivered"),
    [
        ({"A": 1, "B": 1}, {"AB": "A"}, ["AB", "BA"], False, [0, 0]),
        ({"A": 1, "B": 1}, {"AB": "A"}, ["AB", "BA"], True, [0, 0]),
        # B and X still reach each other over eBGP.
        (
            {"A": 1, "B": 1, "X": 2},
            {"AB": "A", "BX": ""},
            ["AB", "AX", "XA", "XB"],
            False,
            [0, 0, 0, 8],
        ),
        # B and C keep their iBGP session, and C still reaches X through B.
        (
            {"A": 1, "B": 1, "C": 1, "X": 2},
            {"AB": "A", "BC": "", "CA": "A", "BX": ""},
            ["AB", "AX", "CA", "CX"],
            False,
            [0, 0, 0, 8],
        ),
        # The directed ring has no adjacency even though each router could
        # reach the others if the individual directions were used.
        (
            {"A": 1, "B": 1, "C": 1, "X": 2},
            {"AB": "A", "BC": "B", "CA": "C", "BX": ""},
            ["AB", "BA", "AX", "XA"],
            False,
            [0, 0, 0, 0],
        ),
        # A cannot announce a route to B over its eBGP session with S.
        ({"S": 2, "A": 1, "B": 1}, {"SA": "", "AB": "A"}, ["SB"], False, [0]),
    ],
    ids=["ip", "mesh", "behind", "third", "ring", "outside"],
)
def test_one_way_igp_links_do_not_connect_routers(
    routers, links, demands, meshed, delivered
):
    """A link has capacity from the named end only, or from both."""
    document = _triangle(100, meshed=meshed)
    document["network"] = {
        "nodes": {name: {"asn": asn} for name, asn in routers.items()},
        "links": {
            pair: {
                "ends": list(pair),
                "capacity": {end: 100 if end in (only or pair) else 0 for end in pair},
            }
            for pair, only in links.items()
        },
    }
    document["demands"] = {
        pair: {"source": pair[0], "destination": pair[1], "rate": 8} for pair in demands
    }
    for question in document["questions"].values():
        question["demands"] = "**"
    model = nm.build_model(document)
    study = _result(model)
    assert study.delivered.tolist() == [delivered]
    with pytest.raises(nm.Refused, match="give the link capacity in both directions"):
        list(_runs(model))


@pytest.mark.parametrize(("limit", "delivered"), [(0, 0), (1, 8)])
def test_a_one_way_link_leaves_only_the_route_through_another_as(limit, delivered):
    model = nm.build_model(_triangle({"S": 100, "T": 0}, limit))
    study = _result(model)
    assert study.delivered.tolist() == [[delivered]]
    loads = dict(
        zip(model.links.addresses, study.from_a[0] + study.from_b[0], strict=True)
    )
    assert loads == {"SP": delivered, "PT": delivered, "ST": 0}
    with pytest.raises(nm.Refused, match="give the link capacity in both directions"):
        list(_runs(model))
    assert nm.divided_systems(model) == {65100}
    found = [(one.node, one.as_path) for one in frontend.refused_routes(model)]
    assert found == ([] if delivered else [("S", (65001, 65100))])


def test_no_lsp_is_expected_over_a_link_without_capacity():
    """S and T would be the ends of LSPs, and no head may switch over by itself."""
    document = _triangle(0, limit=1, meshed=True)
    document["rules"][0] = {"nodes": "**", "set": FACTS | {"switchover": True}}
    assert len(list(_runs(nm.build_model(document)))) == 1
    document["network"]["links"]["ST"]["capacity"] = 100
    with pytest.raises(nm.Refused, match="switchover: true at the head of a mesh"):
        list(_runs(nm.build_model(document)))


def test_a_demand_without_traffic_needs_no_route():
    document = _document(*MATRIX["one site AS"][:-1], meshed=False)
    assert _only(document, "plane-static")
    document["demands"]["d"]["rate"] = 0
    assert _only(document, "plane-static", "plane-timed") == ()


def test_questions_are_not_asked_where_no_as_number_has_several_parts(monkeypatch):
    asked = []

    def ask(model, name, ask=nm.ask):
        asked.append(name)
        return ask(model, name)

    monkeypatch.setattr(nm, "ask", ask)
    names = "plane-static", "plane-timed", "site-work-static", "site-work-timed"
    # Work can divide an AS, so its questions are asked.
    assert _only(_document(*MATRIX["apart"][:-1], meshed=False), *names) == ()
    assert sorted(asked) == ["site-work-static", "site-work-timed"]
    asked.clear()
    assert _only(_document(*MATRIX["one site AS, 3"][:-1], meshed=False), *names) == ()
    assert sorted(asked) == sorted(names)


@pytest.mark.parametrize("seed", range(12))
def test_what_work_leaves_alone_is_found_without_settling_it_again(seed, monkeypatch):
    rng = random.Random(seed)
    document = _random(rng, meshed=seed % 2 == 1)
    phases = [{"drain": "soft"}, {"after": 5, "effect": "down"}]
    kind = "links" if seed % 3 else "nodes"
    document["maintenance"]["work"] |= {
        "select": {kind: sorted(document["network"][kind])},
        "phases": phases[seed % 2 :] if seed % 4 else phases,
    }
    if seed % 2:
        document["maintenance"]["work"]["phases"][0].pop("after", None)
    quick = _only(document, "work-static")
    settled = _refused_routes._Settled
    monkeypatch.setattr(settled, "leaves_as_is", lambda *_: False)
    assert quick == _only(document, "work-static")


def _random(rng, meshed):
    """A connected network of few AS numbers, so that many ASes have several parts."""
    names = [f"r{i}" for i in range(rng.randint(4, 8))]
    numbers = rng.randint(2, 4)
    nodes = {
        name: {
            "asn": rng.randint(1, numbers),
            "ebgp_export": rng.choice(["all", "all", "own"]),
            "allowas_in": rng.randint(0, 3),
        }
        for name in names
    }
    pairs = [(names[rng.randrange(i)], names[i]) for i in range(1, len(names))]
    pairs += [rng.sample(names, 2) for _ in range(rng.randint(1, len(names)))]
    links = {
        f"l{i}": {
            "ends": list(pair),
            "capacity": rng.choice([10, 20, 40, 100]),
            "metric": rng.randint(1, 3),
        }
        for i, pair in enumerate(pairs)
    }
    demands = {}
    for i in range(3):
        source, destination = rng.sample(names, 2)
        demands[f"d{i}"] = {
            "source": source,
            "destination": destination,
            "rate": rng.randint(1, 25),
            "priority": i // 2,
        }
    cut = {"any": 2, "links": rng.sample(sorted(links), 2), "effect": "down"}
    if rng.random() < 0.3:
        cut = {"nodes": rng.choice(names), "effect": "down"}
    work = {
        "select": {"nodes": rng.choice(names)},
        "phases": [{"drain": "soft"}],
        "duration": 500000,
        "order": [],
    }
    static = {"type": "placement", "demands": "**"}
    timed = {"type": "loss_over_time", "demands": "**", "horizon": 90000}
    wan = _domain(
        {"te": _mesh(["d0", "d1"], rng.randint(1, 3))} if meshed else None,
        "open_r" if meshed else rng.choice(["shortest_paths", "open_r"]),
        rng.random() < 0.8,
        rng.randint(1, 3),
    )
    return {
        "units": {"rate": "Gb/s", "time": "ms", "resolution": 1},
        "network": {"nodes": nodes, "links": links},
        "rules": [
            {"nodes": "**", "set": FACTS},
            {"links": "**", "set": {"delay": 1}},
        ],
        "domains": {"wan": wan},
        "demands": demands,
        "failures": {"cut": cut},
        "maintenance": {"work": work},
        "questions": {
            "cut-static": static | {"failures": "cut"},
            "cut-timed": timed | {"failures": "cut"},
            "work-static": static | {"maintenance": {"work": {"any": 1}}},
            "work-timed": timed | {"maintenance": ["work"]},
        },
    }


@pytest.mark.parametrize("meshed", [False, True])
@pytest.mark.timeout(120)
def test_random_policies_settle_as_in_the_simulator(meshed):
    rng, repeated, settled = random.Random(11), 0, 0
    for _ in range(30):
        model = nm.build_model(_random(rng, meshed))
        plan = nm.ask(model, "cut-static").bgp
        repeated += len(set(plan.part.values())) > len(set(plan.asn.values()))
        for state in "cut", "work":
            request = nm.ask(model, f"{state}-static")
            answer = frontend.run(request, workers=1, evidence=True).studies[0]
            if answer.status[-1] != "ok":
                continue
            study = _result(model, f"{state}-static")
            *_, run = _runs(model, f"{state}-timed")
            assert _settled(study, len(study.status) - 1) == run
            settled += 1
    assert repeated >= 10 and settled >= 50
