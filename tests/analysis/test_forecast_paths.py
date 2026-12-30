"""Paths laid for a forecast, and the traffic that arrives on them."""

import random
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from time import sleep

import numpy as np
import pytest

import ngraph as ng
from ngraph._errors import InputError
from ngraph.analysis import placement
from ngraph.analysis.cases import Case
from ngraph.analysis.placement import PlacementQuery, _CaseOffers, _place
from ngraph.analysis.units import UnitsSettings
from ngraph.analysis.workers import finished_cases
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from ngraph.model.elements import Elements
from tests.prepared import prepare

OUTPUTS = ng.Outputs(loads=True, by_tunnel=True, cost=True, plan=True)
A, B, C = range(3)


def one_link(capacity=100):
    return Network(("a", "b"), (A,), (B,), (capacity,), (1,))


def triangle(direct=100, detour=100):
    """A direct link from a to b, and a longer way through c."""
    return Network(
        ("a", "b", "c"), (A, A, C), (B, C, B), (direct, detour, detour), (1, 1, 1)
    )


def te(admission="controlled", *, routing="optimized", mesh=None, **options):
    options = {"traffic_matrix": "forecast", **options}
    routing = ng.CentralizedTE(routing)
    if mesh:
        return ng.Mesh(mesh, 2, routing, admission=admission, **options)
    return ng.ForwardingModel(routing, admission=admission, **options)


def demand(name, rate, forwarding, priority=0, ends=((A,), (B,))):
    return Demand(name, rate, ng.Flow(*ends), forwarding, priority)


def place(network, demands, offers=None, cases=None, outputs=OUTPUTS, q=1):
    prepared = prepare(network, demands={"d": demands}, units=UnitsSettings(q))
    query = PlacementQuery("d")
    cases = cases or (Case(),) * (len(offers) if offers else 1)
    return _place(prepared, query, cases, outputs, 1, offers=offers)


def forward(result, case=0):
    """The load of every link in its written direction."""
    return result.outputs.loads[case][:, 0].tolist()


@pytest.mark.parametrize("admission", ["controlled", "none"])
@pytest.mark.parametrize("mesh", [False, True])
def test_an_earlier_priority_keeps_its_traffic(admission, mesh):
    rows = [
        demand("gold", 40, te(admission, mesh=mesh and "gold")),
        demand("bulk", 50, te(admission, mesh=mesh and "bulk"), 1),
    ]
    result = place(one_link(), rows, [(40, 50), (44, 90)])
    # Of the 134 that arrive, bulk loses the 34 that do not fit.
    assert result.delivered.tolist() == [[40, 50], [44, 56]]
    assert result._offered.tolist() == [[40, 50], [44, 90]]


@pytest.mark.parametrize("admission", ["controlled", "none"])
def test_one_priority_loses_the_same_share_of_each_demand(admission):
    rows = [demand("gold", 40, te(admission)), demand("bulk", 50, te(admission))]
    result = place(one_link(), rows, [(48, 80)], q=0.5)
    # 128 on a link of 100: both keep 100/128, which is 37.5 and 62.5.
    assert (result.delivered * 0.5).tolist() == [[37.5, 62.5]]


@pytest.mark.parametrize(
    ("admission", "loads"), [("controlled", [100, 20, 20]), ("none", [100, 22, 22])]
)
def test_the_forecast_with_headroom_sets_the_shares(admission, loads):
    rows = [demand("d", 80, te(admission, headroom=1.5))]
    # The paths are laid for 120: 100 on the direct link and 20 on the detour.
    result = place(triangle(), rows, [(60,), (120,), (132,)])
    assert forward(result, 0) == [50, 10, 10]
    assert forward(result, 1) == [100, 20, 20]
    # Shares of 5 to 1 offer 110 and 22. Admission control keeps the shares.
    assert forward(result, 2) == loads
    assert result.delivered[:, 0].tolist() == [60, 120, sum(loads[:2])]
    # A unit costs 1 on the direct link and 2 on the detour.
    assert result.outputs.cost[:, 0].tolist() == [70, 140, loads[0] + 2 * loads[1]]


def test_without_headroom_the_detour_is_not_used():
    result = place(triangle(), [demand("d", 80, te())], [(120,)])
    assert forward(result) == [100, 0, 0]
    measured = [demand("d", 80, te(traffic_matrix="measured"))]
    assert forward(place(triangle(), measured, [(120,)])) == [100, 20, 20]


def test_constant_demand_uses_the_paths_of_its_headroom():
    result = place(triangle(), [demand("d", 80, te(headroom=1.5))])
    # Five sixths of 80 is 66 or 67.
    direct, detour, _ = forward(result)
    assert (direct, detour) in ((66, 14), (67, 13))
    assert result.delivered.tolist() == [[80]]


def test_demand_that_did_not_fit_the_forecast_has_no_tunnel():
    rows = [demand("gold", 80, te()), demand("bulk", 50, te(), 1)]
    result = place(one_link(80), rows, [(30, 50)])
    # The link has room for bulk now, but no tunnel was laid for it.
    assert result.delivered.tolist() == [[30, 0]]
    measured = [
        demand("gold", 80, te(traffic_matrix="measured")),
        demand("bulk", 50, te(traffic_matrix="measured"), 1),
    ]
    assert place(one_link(80), measured, [(30, 50)]).delivered.tolist() == [[30, 50]]


def test_the_paths_are_laid_once_for_each_failure_state(monkeypatch):
    laid = []
    lay = _CaseOffers._lay

    def count(self, bound, variant, outputs, item):
        laid.append(item[0].record.pattern)
        return lay(self, bound, variant, outputs, item)

    monkeypatch.setattr(placement._CaseOffers, "_lay", count)
    healthy, cut = Case(), Case(links=(0,))
    result = place(
        triangle(),
        [demand("d", 80, te())],
        [(90,), (110,), (120,), (70,)],
        (healthy, cut, healthy, cut),
    )
    # The controller sees the cut and lays the forecast over the detour.
    assert [forward(result, i) for i in range(4)] == [
        [90, 0, 0],
        [0, 100, 100],
        [100, 0, 0],
        [0, 70, 70],
    ]
    assert len(laid) == 2


@pytest.mark.parametrize("workers", [1, 3])
def test_a_slow_case_does_not_change_the_order_of_errors(workers):
    def solve(case):
        if case in (4, 9):
            sleep(0.01 * (9 - case))
            raise ValueError(case)
        return case * 10

    pool = ThreadPoolExecutor(workers) if workers > 1 else nullcontext()
    with pool as executor:
        found = dict(finished_cases((0, 1, 2, 3), solve, workers, executor))
        assert found == {0: 0, 1: 10, 2: 20, 3: 30}
        with pytest.raises(ValueError, match="4"):
            dict(finished_cases(tuple(range(12)), solve, workers, executor))


def test_the_forecast_itself_is_placed_as_before():
    rows = [
        demand("gold", 70, te()),
        demand("bulk", 90, te(), 1, ((C,), (B,))),
    ]
    plain = [
        demand("gold", 70, te(traffic_matrix="measured")),
        demand("bulk", 90, te(traffic_matrix="measured"), 1, ((C,), (B,))),
    ]
    a, b = place(triangle(), rows), place(triangle(), plain)
    assert np.array_equal(a.delivered, b.delivered)
    assert np.array_equal(a.outputs.loads, b.outputs.loads)
    # Two offers of one demand also share the network with the other demand.
    assert a.delivered.tolist() == [[70, 90]]


@pytest.mark.parametrize(
    ("admission", "late"), [("controlled", [30, 30]), ("none", [30, 40])]
)
def test_several_sources_of_one_mesh_demand_keep_their_paths(admission, late):
    network = Network(("s", "t", "d"), (0, 1), (2, 2), (30, 100), (1, 1))
    row = demand("d", 40, te(admission, mesh="m", routing="equal"), ends=((0, 1), (2,)))
    result = place(network, [row], [(40,), (80,)])
    # Half enters at each source. Of 40 the first link carries 30, and admission
    # control keeps the sources equal.
    assert [forward(result, i) for i in range(2)] == [[20, 20], late]


def test_one_mesh_demand_to_several_tails_is_refused():
    network = Network(("s", "t", "u"), (0, 0), (1, 2), (30, 100), (1, 1))
    row = demand("d", 40, te(mesh="m"), ends=((0,), (1, 2)))
    with pytest.raises(InputError, match="Ask for the tails as separate demands"):
        place(network, [row], [(60,)])


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"headroom": 0.5}, "must be at least 1"),
        ({"headroom": 2, "traffic_matrix": "measured"}, "multiplies a forecast"),
        ({"traffic_matrix": "yesterday"}, "traffic_matrix"),
    ],
)
def test_the_fields_are_checked(options, message):
    with pytest.raises(InputError, match=message):
        te(**options)


def test_only_centralized_te_has_a_forecast():
    with pytest.raises(InputError, match="only CentralizedTE"):
        ng.ForwardingModel(ng.ShortestPaths(), traffic_matrix="forecast")


def admitted(monkeypatch, rows, outputs):
    """The numbers of claims that a run places with admission control, call by call."""
    calls = []
    real = placement.ngc.place_priority

    def spy(graph, claims, **options):
        calls.append(len(claims))
        return real(graph, claims, **options)

    monkeypatch.setattr(placement.ngc, "place_priority", spy)
    place(triangle(), rows, [(30,) * len(rows)], outputs=outputs)
    return calls


def test_a_forecast_is_admitted_only_if_something_reads_what_it_leaves(monkeypatch):
    lossy = {"admission": "none", "headroom": 2}
    gold = demand("gold", 40, te(mesh="gold", **lossy))
    silver = demand("silver", 50, te(mesh="silver", **lossy), 1)
    plain = ng.ForwardingModel(ng.ShortestPaths(), admission="none")
    bulk = demand("bulk", 50, plain, 2)
    loads = ng.Outputs(loads=True)
    assert admitted(monkeypatch, [gold, silver], loads) == []
    # The traffic of `bulk` takes what the meshes leave. Its own admission is not read.
    assert admitted(monkeypatch, [gold, silver, bulk], loads) == [1, 1]
    first = demand("bulk", 50, plain, -1)
    assert admitted(monkeypatch, [first, gold, silver], loads) == []
    # A plan tells how much fits on the LSPs without loss.
    assert admitted(monkeypatch, [gold, silver], ng.Outputs(plan=True)) == [1, 1]


def test_paths_laid_without_admission_are_the_same():
    """Asking for the plan has the forecast admitted."""
    lost = 0
    for seed in range(300):
        draw = random.Random(seed)
        nodes = draw.randint(3, 6)
        links = [(i, (i + 1) % nodes) for i in range(nodes)]
        links += [draw.sample(range(nodes), 2) for _ in range(nodes)]
        network = Network(
            tuple(f"n{i}" for i in range(nodes)),
            *zip(*links, strict=True),
            [draw.randint(0, 9) for _ in links],
            [draw.randint(1, 3) for _ in links],
        )
        rows = []
        for i in range(draw.randint(2, 8)):
            priority = draw.randrange(3)
            model = ng.Mesh(
                f"m{priority}",
                4,
                ng.CentralizedTE("equal", prefer_headroom=priority == 1),
                up_to=priority != 0,
                admission="controlled" if priority == 2 else "none",
                traffic_matrix="forecast",
                headroom=1 + priority,
            )
            a, b = draw.sample(range(nodes), 2)
            rate = draw.randint(0, 9)
            rows.append(demand(f"d{i}", rate, model, priority, ((a,), (b,))))
        offers = [[draw.randint(0, 12) for _ in rows] for _ in range(4)]
        cases = (
            Case(),
            Case(links=(0,)),
            Case(last_resort=Elements(links=(1,))),
            Case(nodes=(0,)),
        )
        brief, full = (
            place(network, rows, offers, cases, ng.Outputs(loads=True, plan=plan))
            for plan in (False, True)
        )
        assert np.array_equal(brief.delivered, full.delivered), seed
        assert np.array_equal(brief.outputs.loads, full.outputs.loads), seed
        lost += np.count_nonzero(brief.delivered < brief.requested)
    assert lost > 1000


@pytest.mark.parametrize("admission", ["controlled", "none"])
@pytest.mark.parametrize("first", [0, 1])
def test_a_forecast_wider_than_one_demand_can_be(admission, first):
    """A forecast of 2^62 units or more is laid for its share, which is all that the links have."""
    network = Network(("a", "b"), (A, A), (B, B), (2**59, 3 * 2**58), (1, 2))
    model = ng.Mesh(
        "m",
        8,
        ng.CentralizedTE("equal"),
        admission=admission,
        traffic_matrix="forecast",
    )
    rows = [
        demand(f"d{i}", rate, model) for i, rate in enumerate((first, 2**61, 2**61))
    ]
    for plan in (False, True):
        result = place(
            network, rows, [(1, 0, 0)], outputs=ng.Outputs(loads=True, plan=plan)
        )
        assert forward(result) == [1, 0]
        if plan:
            (pair,) = result.outputs.plan[0, 0].pairs
            assert pair.design_demand == 2**62 + first
            # Eight LSPs of 5 * 2^55: three and four fit whole, and the last finds 4 * 2^55.
            # A share this large can miss one unit for each 10^12 of the demand.
            assert 0 <= 39 * 2**55 - pair.bandwidth <= 2**62 // 10**12
