"""Refusals use the affected declaration and the graph a case actually solves."""

from fractions import Fraction

import netlab_model as nm
import pytest

import ngraph as ng
from ngraph import frontend
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.max_scale import MaxScaleQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand, PinnedDAG
from tests.prepared import prepare as ng_prepare
from tests.prepared import prepare_request, run_scale


@pytest.mark.parametrize(
    "entry", [prepare_request, frontend.run], ids=["prepare", "run"]
)
@pytest.mark.parametrize("kind", ["placement", "max_scale"])
def test_wcmp_destination_refusal_resolves_the_selected_demand(entry, kind):
    source = {
        "units": {"resolution": 1},
        "network": {
            "nodes": {n: {} for n in "ABCDE"},
            "links": {
                name: {"ends": list(name.upper()), "capacity": 10}
                for name in ("ab", "ac", "bd", "cd", "be", "ce")
            },
        },
        "domains": {
            "net": {
                "nodes": "**",
                "forwarding": {
                    "routing": "wcmp_controller",
                    "scope": "group",
                    "igp_domain": {"nodes": ["B", "C"]},
                    "bgp_edge": {"nodes": ["A", "D", "E"]},
                    "forwarding_groups": {
                        "branch": {
                            "router": "A",
                            "groups": [{"link": "ab"}, {"link": "ac"}],
                        }
                    },
                },
            }
        },
        "demands": {
            "a-unused": {
                "source": "A",
                "destination": "E",
                "mode": "combine",
                "rate": 1,
            },
            "b-good": {"source": "A", "destination": "D", "mode": "combine", "rate": 1},
            "d": {"source": "A", "destination": "D", "mode": "combine", "rate": 4},
        },
        "questions": {
            "fit": {
                "type": kind,
                "demands": ["b-good", "d"],
                **({"resolution": 0.25} if kind == "max_scale" else {}),
            }
        },
    }
    for destination in ("D", "E"):
        source["demands"]["d"]["destination"] = destination
        request = nm.ask(nm.build_model(source), "fit")
        assert tuple(request.demands.rows) == (1, 2)
        assert entry(request).q == 1
    source["demands"]["d"]["destination"] = ["D", "E"]
    request = nm.ask(nm.build_model(source), "fit")
    with pytest.raises(nm.Refused) as refused:
        entry(request)
    (issue,) = refused.value.refusals
    assert (issue.rule, issue.elements) == ("engine-refused", ("d",))
    assert issue.places[0].key_path == ("domains", "net", "forwarding")
    cause = refused.value.__cause__
    assert isinstance(cause, ng.InputError)
    assert cause.path == ("demands", "fit", 1, "forwarding", "destinations")
    assert "needs one destination router" in cause.reason


def _limit_cases(reverse=1):
    # Physical costs are 2*M + 2, the two private arcs cost 1 apiece.
    at_limit = ng.Case(metrics={0: 2**61 - 2})
    below = ng.Case(
        metrics={
            ng.DirectedLink(0, 0): 2**61 - 2,
            ng.DirectedLink(0, reverse): 2**61 - 3,
        }
    )
    return at_limit, below


@pytest.mark.parametrize("query_type", [CapacityQuery])
@pytest.mark.parametrize("attachment", ["ingress", "egress"])
def test_case_metric_sum_checks_effective_graphs_in_caller_order(
    query_type, attachment
):
    if attachment == "ingress":
        net = Network(tuple("ABC"), (0, 1), (2, 2), (1, 1), (1, 1))
        pair = ng.Flow((0, 1), (2,))
        forwarding = ng.Mesh("m", 1, ng.CentralizedTE("optimized"), admission="none")
        options = {"offer": 2}
    else:
        net = Network(tuple("ABC"), (0, 0), (1, 2), (1, 1), (1, 1))
        pair = ng.Flow((0,), (1, 2))
        forwarding = ng.ForwardingModel(ng.CentralizedTE("optimized"))
        options = {}
    prepared = ng_prepare(net, units=UnitsSettings(1))
    query = query_type((pair,), forwarding, **options)
    at_limit, below = _limit_cases(int(net.link_target[0]))
    if attachment == "egress":
        from dataclasses import replace

        marks = ng.Elements(nodes=(1,))
        at_limit, below = (
            replace(case, last_resort=marks) for case in (at_limit, below)
        )
    bad_link = ng.Case(links=(2,))
    assert query.run(prepared, cases=(below,)) is not None
    for cases, index in (
        ((at_limit,), 0),
        ((at_limit, bad_link), 0),
        ((below, at_limit), 1),
    ):
        with pytest.raises(ng.InputError) as caught:
            query.run(prepared, cases=cases)
        assert caught.value.path == ("cases", index, "metrics")
        assert caught.value.value == 2**62
    with pytest.raises(ng.InputError) as caught:
        query.run(prepared, cases=(below, bad_link, at_limit))
    assert caught.value.path == ("cases", 1, "links", 0)


def test_same_metric_override_fits_the_graph_without_private_arcs():
    net = Network(tuple("ABC"), (0, 1), (2, 2), (1, 1), (1, 1))
    prepared = ng_prepare(net, units=UnitsSettings(1))
    query = CapacityQuery(
        (ng.Flow((0,), (2,)),), ng.ForwardingModel(ng.ShortestPaths())
    )
    at_limit, _ = _limit_cases()
    assert query.run(prepared, cases=(at_limit,)).delivered.tolist() == [[1]]


def test_first_hop_reranking_does_not_spend_metric_range_on_an_unused_arc():
    # A and X have two shortest routes of cost 3 to Z.
    # A-B-Z and X-B-Z have two hops, the common suffix through C-D three.
    # The synthesized first-hop graph increases A-B and X-B by one but
    # decreases B-Z only once, reaching the limit unless the unused Q-R
    # metric is lowered. The authored case graph itself is one below.
    wire_data = (
        (0, 2, 1),
        (1, 2, 1),
        (2, 5, 2),
        (0, 3, 1),
        (1, 3, 1),
        (3, 4, 1),
        (4, 5, 1),
    )
    a, b, metrics = zip(*wire_data, strict=True)
    unused = 2**62 - 2 * sum(metrics) - 2
    network = Network(
        ("A", "X", "B", "C", "D", "Z", "Q", "R"),
        (*a, 6),
        (*b, 7),
        (1,) * 8,
        (*metrics, (unused, 1)),
    )
    prepared = ng_prepare(network, units=UnitsSettings(1))
    query = CapacityQuery(
        (ng.Flow((0, 1), (5,)),),
        ng.ForwardingModel(ng.ShortestPaths(), admission="none"),
    )
    case = ng.Case(prefix_metrics={5: 1})
    assert query.run(prepared, cases=(case,)).delivered.tolist() == [[2]]


def test_egress_capacity_sum_refuses_the_first_case_before_a_later_bad_link():
    net = Network(
        ("A", "B", "C"),
        (0, 0),
        (1, 2),
        ((2**61 - 1, 0), (2**61 - 1, 0)),
        (1, 1),
    )
    prepared = ng_prepare(net, units=UnitsSettings(1))
    query = CapacityQuery(
        (ng.Flow((0,), (1, 2)),),
        ng.ForwardingModel(ng.CentralizedTE("optimized")),
    )
    marks = ng.Elements(nodes=(1,))
    overflow = ng.Case(last_resort=marks)
    valid = ng.Case(
        capacities={ng.DirectedLink(0, 0): 1, ng.DirectedLink(1, 0): 1},
        last_resort=marks,
    )
    assert query.run(prepared, cases=(valid,)).delivered.tolist() == [[2]]
    with pytest.raises(ng.UnitRangeError) as caught:
        query.run(prepared, cases=(valid, overflow, ng.Case(links=(2,))))
    assert caught.value.path == ("cases", 1, "last_resort", "nodes")
    assert caught.value.units == 2**63 - 2


# Each typed entry shares a two-link network and varies only its pooling law.
_QUERY_SHAPES = (
    (PlacementQuery, False),
    (PlacementQuery, True),
    (MaxScaleQuery, False),
    (MaxScaleQuery, True),
    (CapacityQuery, False),
    (CapacityQuery, True),
)
_QUERY_IDS = [
    f"{kind.__name__}-{'pool' if pooled else 'physical'}"
    for kind, pooled in _QUERY_SHAPES
]


def _evaluate_query(query, prepared, **kwargs):
    if isinstance(query, MaxScaleQuery):
        return run_scale(query, prepared, **kwargs)
    return query.run(prepared, **kwargs)


def _typed_query(shape, *, wrong_name=False, offer=2):
    kind, pooled = shape
    flow = ng.Flow((0, 1) if pooled else (0,), (2,))
    forwarding = (
        ng.Mesh("m", 1, ng.CentralizedTE("optimized"), admission="none")
        if pooled
        else ng.ForwardingModel(ng.ShortestPaths(), admission="none")
    )
    if kind in (PlacementQuery, MaxScaleQuery):
        return kind("unknown" if wrong_name else "r"), {
            "r": (Demand("d", 2, flow, forwarding),)
        }
    if wrong_name:
        flow = ng.Flow(flow.sources, (3,))
    return kind((flow,), forwarding, offer=offer), {}


def _typed_network(capacity=1):
    return Network(("A", "B", "C"), (0, 1), (2, 2), (capacity,) * 2, (1, 1))


@pytest.mark.parametrize("shape", _QUERY_SHAPES, ids=_QUERY_IDS)
@pytest.mark.parametrize("entry", ["plan", "run"])
def test_typed_query_entries_check_names(shape, entry):
    query, rosters = _typed_query(shape, wrong_name=True)
    net = _typed_network()
    units = UnitsSettings(1)
    if entry == "plan":

        def call():
            return ng_prepare(net, demands=rosters, queries=(query,), units=units)

        root = ("queries", 0)
    else:
        prepared = ng_prepare(net, demands=rosters, units=units)

        def call():
            return _evaluate_query(query, prepared)

        root = ("query",)
    with pytest.raises(ng.InputError) as caught:
        call()
    field = (
        ("demands",)
        if shape[0] in (PlacementQuery, MaxScaleQuery)
        else ("pairs", 0, "destinations", 0)
    )
    assert caught.value.path == (*root, *field)


@pytest.mark.parametrize("shape", _QUERY_SHAPES, ids=_QUERY_IDS)
def test_typed_query_planning_checks_the_physical_sum(shape):
    query, rosters = _typed_query(shape)
    with pytest.raises(ng.UnitRangeError) as caught:
        ng_prepare(
            _typed_network(2**60),
            demands=rosters,
            queries=(query,),
            units=UnitsSettings(1),
        )
    assert caught.value.path == ("network", "link_capacity")
    assert caught.value.units == 2**62


@pytest.mark.parametrize("shape", _QUERY_SHAPES, ids=_QUERY_IDS)
def test_each_typed_query_rejects_an_overflowing_case_graph(shape):
    query, rosters = _typed_query(shape)
    prepared = ng_prepare(_typed_network(), demands=rosters, units=UnitsSettings(1))
    # The physical arcs contribute 2*M + 2. A pool adds two more unit costs.
    bound = ng.Case(metrics={0: 2**61 - (2 if shape[1] else 1)})
    with pytest.raises(ng.InputError) as caught:
        _evaluate_query(query, prepared, cases=(ng.Case(), bound, ng.Case(links=(3,))))
    assert caught.value.path == ("cases", 1, "metrics")
    assert caught.value.value == 2**62


@pytest.mark.parametrize("shape", _QUERY_SHAPES[4:8], ids=_QUERY_IDS[4:8])
@pytest.mark.parametrize("entry", ["plan", "run"])
def test_capacity_check_amount_ranges_in_each_pool_mode(shape, entry):
    query, _ = _typed_query(shape, offer=2**62)
    net = _typed_network()
    units = UnitsSettings(1)
    if entry == "plan":

        def call():
            return ng_prepare(net, units=units, queries=(query,))

        path = ("queries", 0, "offer")
    else:
        prepared = ng_prepare(net, units=units)

        def call():
            return query.run(prepared)

        path = ("query", "offer")
    with pytest.raises(ng.UnitRangeError) as caught:
        call()
    assert caught.value.path == path and caught.value.units == 2**62


@pytest.mark.parametrize("kind", [PlacementQuery, MaxScaleQuery])
def test_prepared_wcmp_questions_apply_controller_rules_to_failure_cases(kind):
    net = Network(("S", "T"), (0,), (1,), (1,), (1,))
    control = ng.WCMPController(
        scope="group",
        igp_domain=(0,),
        bgp_edge=(1,),
        forwarding_groups=(
            ng.ForwardingGroup(0, (ng.ControllerGroup(1, ng.DirectedLink(0, 0)),)),
        ),
    )
    roster = (Demand("d", 1, ng.Flow((0,), (1,)), ng.ForwardingModel(control)),)
    prepared = ng_prepare(net, demands={"r": roster}, units=UnitsSettings(1))
    with pytest.raises(ng.InputError) as caught:
        _evaluate_query(kind("r"), prepared, cases=(ng.Case(links=(0,)),))
    assert caught.value.path == (
        "demands",
        "r",
        0,
        "forwarding",
        "forwarding_groups",
        "S",
    )


@pytest.mark.parametrize("pooled", [False, True])
def test_placement_plan_and_run_range_check_scaled_amounts_in_both_pool_modes(pooled):
    _, rosters = _typed_query((PlacementQuery, pooled))
    network, units = _typed_network(), UnitsSettings(1)
    query = PlacementQuery("r", scale=2**61)
    with pytest.raises(ng.UnitRangeError) as planned:
        ng_prepare(network, demands=rosters, queries=(query,), units=units)
    assert planned.value.path == ("queries", 0, "scale")
    prepared = ng_prepare(network, demands=rosters, units=units)
    with pytest.raises(ng.UnitRangeError) as runtime:
        query.run(prepared)
    assert runtime.value.path == ("query", "scale")


@pytest.mark.parametrize(
    "entry", [prepare_request, frontend.run], ids=["prepare", "run"]
)
@pytest.mark.parametrize(
    ("question", "pooled"),
    [
        ("placement", False),
        ("placement", True),
        ("max_scale", False),
        ("max_scale", True),
        ("max_flow", False),
    ],
)
def test_frontend_graph_sum_checks_all_typed_question_modes(entry, question, pooled):
    source = {
        "units": {"resolution": 1},
        "network": {
            "nodes": {n: {} for n in "ABC"},
            "links": {
                "ac": {"ends": ["A", "C"], "capacity": 2**61 if not pooled else 1},
                "bc": {"ends": ["B", "C"], "capacity": 1},
            },
        },
        "domains": {
            "net": {
                "nodes": "**",
                "forwarding": {"routing": "shortest_paths"},
            }
        },
        "questions": {"fit": {"type": question}},
    }
    if question == "max_flow":
        source["questions"]["fit"].update(source="A", destination="C")
    else:
        source["questions"]["fit"]["demands"] = "load"
        source["demands"] = {
            "load": {
                "source": ["A", "B"] if pooled else "A",
                "destination": "C",
                "mode": "combine",
                "rate": 2**61 if pooled else 1,
            }
        }
        if pooled:
            source["domains"]["net"]["meshes"] = {
                "m": {
                    "demands": "load",
                    "routing": "centralized_te",
                    "source_allocation": "optimized",
                    "count": 1,
                    "admission": "none",
                }
            }
    if question == "max_scale":
        source["questions"]["fit"]["resolution"] = 0.25
    request = nm.ask(nm.build_model(source), "fit")
    with pytest.raises(nm.Refused) as refused:
        entry(request)
    (issue,) = refused.value.refusals
    assert issue.rule == "engine-refused"
    cause = refused.value.__cause__
    assert isinstance(cause, ng.UnitRangeError)
    assert cause.units == 2**62 + (4 if pooled else 2)


def _recorded_range_model():
    from pathlib import Path

    import yaml

    fixtures = yaml.safe_load(
        Path(__file__).with_name("fixtures").joinpath("cases-tables.yaml").read_text()
    )
    (source,) = next(
        case for case in fixtures["cases"] if case["id"].startswith("E09-")
    )["docs"]
    doc = yaml.safe_load(source)
    doc["questions"].pop("n")
    doc["units"] = {"resolution": 1}
    return doc


def _recorded_range_request(doc):
    network_only = {
        key: value for key, value in doc.items() if key not in {"results", "questions"}
    }
    doc["results"]["one"]["model"]["digest"] = nm.view_digest(
        nm.build_model(network_only)
    )
    return nm.ask(nm.build_model(doc), "q")


@pytest.mark.parametrize(
    "entry", [prepare_request, frontend.run], ids=["prepare", "run"]
)
def test_recorded_table_ranges_are_checked_before_replay(entry):
    for capacity, error_path in (
        (2**62, ("network", "link_capacity", 0)),
        (2**61, ("network", "link_capacity")),
    ):
        doc = _recorded_range_model()
        doc["network"]["links"]["st"]["capacity"] = capacity
        with pytest.raises(nm.Refused) as refused:
            entry(_recorded_range_request(doc))
        assert refused.value.refusals[0].rule == "engine-refused"
        cause = refused.value.__cause__
        assert isinstance(cause, ng.UnitRangeError)
        assert cause.path == error_path and cause.units == 2**62


@pytest.mark.parametrize(
    "entry", [prepare_request, frontend.run], ids=["prepare", "run"]
)
def test_recorded_table_rate_refusal_names_the_authored_demand(entry):
    doc = _recorded_range_model()
    doc["network"]["links"]["st"]["capacity"] = 10
    doc["demands"]["d"]["rate"] = 1
    assert entry(_recorded_range_request(doc)).q == 1
    doc["demands"]["d"]["rate"] = 2**62
    with pytest.raises(nm.Refused) as caught:
        entry(_recorded_range_request(doc))
    (issue,) = caught.value.refusals
    assert (issue.rule, issue.places[0].key_path, issue.elements) == (
        "engine-refused",
        ("demands", "d", "rate"),
        ("d",),
    )
    cause = caught.value.__cause__
    assert isinstance(cause, ng.UnitRangeError) and cause.units == 2**62


def test_pooled_demand_rate_is_checked_at_the_row():
    net = _typed_network(3)
    units = UnitsSettings(1)
    mesh = ng.Mesh("m", 1, ng.CentralizedTE("optimized"), admission="none")
    flow = ng.Flow((0, 1), (2,))

    def bind(rate):
        roster = (Demand("d", rate, flow, mesh),)
        return ng_prepare(net, demands={"r": roster}, units=units)

    accepted = PlacementQuery("r").run(bind(2))
    assert accepted.delivered.tolist() == [[2]]
    assert len(accepted.ingress) == 2
    with pytest.raises(ng.UnitRangeError) as caught:
        bind(2**62)
    assert caught.value.path == ("demands", "r", 0, "rate")
    assert caught.value.units == 2**62


def test_mesh_constructor_refuses_wcmp_controller_routing():
    controller = ng.WCMPController()
    with pytest.raises(ng.InputTypeError) as caught:
        ng.Mesh("m", 1, controller)
    assert caught.value.path == ("routing",)
    assert caught.value.value is controller
    assert "write CentralizedTE or DistributedTE" in caught.value.reason


@pytest.mark.parametrize("maximum", [Fraction(1, 2), 1])
def test_max_scale_checks_offer_dependent_case_sum_at_each_probe(maximum):
    rate = 3 * 2**58
    net = Network(
        tuple("ABCD"), (0, 1, 3, 3), (2, 2, 0, 1), ((rate // 2, 0),) * 4, (1,) * 4
    )
    mesh = ng.Mesh("pool", 1, ng.CentralizedTE("optimized"), admission="none")
    te = ng.ForwardingModel(ng.CentralizedTE("optimized"))
    roster = (
        Demand("in", rate, ng.Flow((0, 1), (2,)), mesh),
        Demand("out", rate, ng.Flow((3,), (0, 1)), te, priority=1),
    )
    prepared = ng_prepare(net, units=UnitsSettings(1), demands={"r": roster})
    marked = ng.Case(last_resort=ng.Elements(nodes=(0,)))
    half = Fraction(1, 2)
    placed = PlacementQuery("r", half).run(prepared, cases=(marked,))
    assert placed.delivered.tolist() == [[rate // 2, rate // 2]]
    search = dict(resolution=half, up_to=maximum)
    (result,) = run_scale(MaxScaleQuery("r"), prepared, cases=(marked,), **search)
    assert result.scale == half
    assert result.best.delivered.tolist() == placed.delivered.tolist()
    best = result.history[result.best_probe]
    assert (best.scale, best.outcome) == (half, "feasible")
    # The effective graph totals 5*rate + 6 at half scale and 7*rate + 2 at full scale.
    assert 5 * rate + 6 < 2**62 <= 7 * rate + 2
    if maximum == half:
        assert len(result.history) == 1
    else:
        assert len(result.history) == 2 and result.stop_reason == "offer_range"
        last = result.history[0]
        assert (last.scale, last.outcome) == (1, "range")
        refusal = last.range_refusal
        assert (refusal.path, refusal.reason, refusal.q, refusal.units) == (
            ("cases", 0, "last_resort", "nodes"),
            "capacity_sum",
            1,
            7 * rate + 2,
        )


@pytest.mark.parametrize(
    "mesh_admission",
    [None, "controlled", "none"],
    ids=["physical", "controlled-pool", "lossy-pool"],
)
@pytest.mark.parametrize(
    ("order", "error_path"),
    [
        (("overflow",), ("cases", 0, "last_resort", "nodes")),
        (("overflow", "unknown"), ("cases", 0, "last_resort", "nodes")),
        (("unknown", "overflow"), ("cases", 0, "links", 0)),
        (("below",), None),
    ],
    ids=["overflow", "overflow-first", "unknown-first", "one-unit-lower"],
)
def test_max_scale_checks_fixed_case_sum_before_search(
    mesh_admission, order, error_path
):
    capacity = 2**60
    names = tuple("ABC")
    sources, targets = (0, 0), (1, 2)
    capacities = ((capacity, 0), (capacity - 1, 0))
    forwarding = ng.ForwardingModel(ng.CentralizedTE("optimized"))
    roster = (Demand("ordinary", 2, ng.Flow((0,), (1, 2)), forwarding),)
    if mesh_admission is not None:
        # This disjoint pool adds 4 physical units and 6 ingress floor units.
        # Reducing the ordinary B/C component by 10 keeps the fixed sum exact.
        # In lossy mode the nominal ingress offer is 4, higher than its floor of 3.
        names += tuple("XYZ")
        sources, targets = (*sources, 3, 4), (*targets, 5, 5)
        capacities = ((capacity, 0), (capacity - 6, 0), (2, 0), (2, 0))
        mesh = ng.Mesh(
            "pool", 1, ng.CentralizedTE("optimized"), admission=mesh_admission
        )
        roster += (Demand("pool", 4, ng.Flow((3, 4), (5,)), mesh, priority=1),)
    net = Network(names, sources, targets, capacities, (1,) * len(sources))
    prepared = ng_prepare(net, units=UnitsSettings(1), demands={"r": roster})
    marked = ng.Elements(nodes=(1,))
    table = {
        "overflow": ng.Case(last_resort=marked),
        "unknown": ng.Case(links=(len(sources),)),
        "below": ng.Case(
            last_resort=marked, capacities={ng.DirectedLink(0, 0): capacity - 1}
        ),
    }
    cases = tuple(table[name] for name in order)
    half = Fraction(1, 2)
    search = dict(resolution=half, up_to=half)
    query = MaxScaleQuery("r")
    if error_path is None:
        (result,) = run_scale(query, prepared, cases=cases, **search)
        assert result.scale == half
        assert [(probe.scale, probe.outcome) for probe in result.history] == [
            (half, "feasible")
        ]
    elif order[0] == "overflow":
        with pytest.raises(ng.UnitRangeError) as caught:
            run_scale(query, prepared, cases=cases, **search)
        assert (caught.value.path, caught.value.units, caught.value.q) == (
            error_path,
            2**62,
            1,
        )
    else:
        with pytest.raises(ng.InputError) as caught:
            run_scale(query, prepared, cases=cases, **search)
        assert caught.value.path == error_path
        assert caught.value.reason == "unknown link"
        assert caught.value.value == len(sources)


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("workers", [1, 2])
def test_installed_forwarding_checks_each_case_before_the_next(pooled, workers):
    net = _typed_network(10)
    routing = (
        ng.Mesh("m", 1, ng.CentralizedTE("optimized"), admission="none")
        if pooled
        else ng.ForwardingModel(ng.ShortestPaths())
    )
    pair = ng.Flow((0, 1) if pooled else (0,), (2,))
    prepared = ng_prepare(
        net,
        units=UnitsSettings(1),
        demands={"r": (Demand("d", 3, pair, routing),)},
    )
    query = PlacementQuery("r")
    link = ng.DirectedLink(0, 0)
    reduced = ng.Case(capacities={link: 2})
    restored, unknown = ng.Case(), ng.Case(links=(2,))
    source = query.run(prepared, cases=(reduced,), outputs=ng.Outputs(forwarding=True))
    (installed,) = source.outputs.forwarding
    for cases, field, reason in (
        ((restored,), ("capacities", 0, 0), "exceeds installed capacity"),
        ((unknown,), ("links", 0), "unknown link"),
        ((unknown, restored), ("links", 0), "unknown link"),
        ((restored, unknown), ("capacities", 0, 0), "exceeds installed capacity"),
    ):
        with pytest.raises(ng.InputError) as caught:
            installed._run(cases=cases, workers=workers)
        assert caught.value.path == ("cases", 0, *field)
        assert reason in caught.value.reason
        assert caught.value.value == (10 if field[0] == "capacities" else 2)
    assert installed._run(cases=(reduced,), workers=workers).delivered.tolist() == (
        source.delivered.tolist()
    )
    for masked in (ng.Case(edges=(link,)), ng.Case(links=(0,)), ng.Case(nodes=(0,))):
        assert installed._run(cases=(masked,), workers=workers).cases == (masked,)


@pytest.mark.parametrize("kind", [PlacementQuery, MaxScaleQuery, CapacityQuery])
def test_pinned_case_residual_refuses_before_a_later_invalid_case(kind):
    net = Network(("A", "B"), (0,), (1,), (10,), (1,))
    pair = ng.Flow((0,), (1,))
    forwarding = ng.ForwardingModel(
        PinnedDAG("s", allocation="weighted", residual=((4, 0),)),
        supports={"s": (ng.DirectedLink(0, 0),)},
    )
    roster = {"r": (Demand("d", 1, pair, forwarding),)}
    prepared = ng_prepare(net, demands=roster, units=UnitsSettings(1))
    query = (
        kind("r")
        if kind in (PlacementQuery, MaxScaleQuery)
        else kind((pair,), forwarding)
    )
    with pytest.raises(ng.InputError) as caught:
        _evaluate_query(
            query,
            prepared,
            cases=(ng.Case(capacities={ng.DirectedLink(0, 0): 3}), ng.Case(links=(1,))),
        )
    assert caught.value.path == ("cases", 0, "capacities", 0, 0)
    assert "below the residual snapshot" in caught.value.reason


@pytest.mark.parametrize("kind", [CapacityQuery])
def test_capacity_refuse_roster_only_controllers(kind):
    with pytest.raises(ng.InputError) as caught:
        kind(
            (ng.Flow((0,), (1,)),),
            ng.ForwardingModel(ng.WCMPController()),
        )
    prefix = ("query",) if kind is CapacityQuery else ()
    assert caught.value.path == (*prefix, "forwarding", "routing")
    assert "programs a roster" in caught.value.reason


@pytest.mark.parametrize("kind", ["placement", "max_scale", "max_flow", "replay"])
def test_author_names_refuse_before_a_frontend_request_exists(kind):
    source = {
        "network": {
            "nodes": {"A": {}, "B": {}},
            "links": {"ab": {"ends": ["A", "B"], "capacity": 1}},
        },
        "domains": {
            "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
        },
        "demands": {"load": {"source": "A", "destination": "B", "rate": 1}},
    }
    if kind == "max_flow":
        question = {"type": kind, "source": "missing", "destination": "B"}
        key = "source"
    elif kind == "replay":
        question = {
            "type": "placement",
            "demands": "load",
            "forwarding": {"table": "missing"},
        }
        key = "forwarding"
    else:
        question = {"type": kind, "demands": "missing"}
        key = "demands"
    source["questions"] = {"fit": question}
    with pytest.raises(nm.Refused) as refused:
        nm.ask(nm.build_model(source), "fit")
    assert any(
        place.key_path[:3] == ("questions", "fit", key)
        for issue in refused.value.refusals
        for place in issue.places
    )
