"""Exercise indexed demand trees and named rosters on the public engine path."""

from dataclasses import replace
from fractions import Fraction

import numpy as np
import pytest

import ngraph as t3api
from ngraph import (
    ControllerGroup,
    Flow,
    ForwardingGroup,
    ForwardingModel,
    InputError,
    PinnedRoutes,
    RouteSpec,
    ShortestPaths,
    WCMPController,
)
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import DirectedLink, Network
from ngraph.model.demand import Demand, Split, Unplaced
from tests.forwarding_inputs import OPTIMIZED, declared
from tests.prepared import prepare

_TE = t3api.Mesh("te-16", 16, t3api.CentralizedTE("optimized", prefer_headroom=True))
_ONE = UnitsSettings(1)


def line(capacity=10):
    return Network(("A", "B"), (0,), (1,), (capacity,), (1,))


def flow():
    return Flow((0,), (1,))


def delivered(prepared, roster):
    answer = PlacementQuery(roster if isinstance(roster, str) else roster.name).run(
        prepared
    )
    return int(answer.delivered[0].sum())


def test_nested_split_order_and_discarded_shares():
    children = [flow(), flow()]
    tree = Split((Split(children), flow()))
    children.clear()
    prepared = prepare(
        line(100),
        demands={
            "r": (
                Demand(
                    "nested",
                    11,
                    tree,
                    priority=1,
                    forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
                ),
                Demand(
                    "partial",
                    5,
                    Split((Unplaced("outside"), flow(), Unplaced("quota"))),
                    priority=0,
                    forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
                ),
                Demand(
                    "absent",
                    0,
                    Unplaced("absent"),
                    forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
                ),
            )
        },
        units=_ONE,
    )
    answer = PlacementQuery("r").run(prepared)
    identities = [row.id for row in prepared.rosters["r"]._demands]
    assert list(
        zip(
            identities,
            map(int, answer.reference),
            map(int, answer.delivered[0]),
            strict=True,
        )
    ) == [
        ("partial|1", 2, 2),
        ("nested|0", 3, 3),
        ("nested|1", 3, 3),
        ("nested|2", 5, 5),
    ]
    assert [
        (a.demand, a.declared, a.resolved, a.discarded) for a in answer.accounting
    ] == [("nested", 11, 11, 0), ("partial", 5, 2, 3), ("absent", 0, 0, 0)]
    assert [(s.branch, s.reason, s.units) for s in answer.accounting[1].discards] == [
        ((0,), "outside", 2),
        ((2,), "quota", 1),
    ]
    assert [(s.reason, s.units) for s in answer.accounting[2].discards] == [
        ("absent", 0)
    ]


def test_flow_and_split_input_checks():
    diagonal = Flow((0,), (0,))
    with pytest.raises(ValueError, match="demand leaf must have disjoint endpoints"):
        prepare(
            line(),
            demands={
                "r": (
                    Demand(
                        "d",
                        1,
                        diagonal,
                        forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
                    ),
                )
            },
        )
    with pytest.raises(
        ValueError, match=r"^sources: expected nonempty distinct node indices, got"
    ):
        Flow((), (1,))
    with pytest.raises(ValueError, match="^children: expected at least one child"):
        Split(())
    with pytest.raises(ValueError, match="node index outside the network"):
        prepare(
            line(),
            demands={
                "r": (
                    Demand(
                        "d",
                        1,
                        Flow((1,), (2,)),
                        forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
                    ),
                )
            },
        )
    prepared = prepare(
        line(),
        demands={
            "r": (
                Demand(
                    "d",
                    1,
                    Flow((np.int64(0),), (1,)),
                    forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
                ),
            )
        },
        units=_ONE,
    )
    assert delivered(prepared, "r") == 1


def test_all_planned_capacity_queries_choose_one_quantum():
    question = CapacityQuery((Flow((0,), (1,)),), OPTIMIZED)
    tiny = replace(question, offer=Fraction(1, 1_000_000))
    assert prepare(line(2), queries=(question,))._topology.q == 2**-11
    for questions in ((question, tiny), (tiny, question)):
        result = prepare(line(2), queries=questions)
        assert result._topology.q == 2**-30
        assert result.units_report.input_bound.amount == Fraction(1, 1_000_000)


def test_indexed_demand_tree_keeps_whole_unit_accounting():
    prepared = prepare(
        Network(("A", "B", "spare", "single"), (0,), (1,), (32,), (1,)),
        demands={
            "r": (
                Demand(
                    "d",
                    9,
                    Split(
                        (Flow((0, 2), (1,)), Split((Flow((3,), (1,)), Unplaced("cut"))))
                    ),
                    forwarding=declared(_TE),
                ),
            )
        },
        units=_ONE,
    )
    result = PlacementQuery("r").run(prepared)
    (account,) = result.accounting
    assert (
        account.declared,
        account.resolved,
        account.discarded,
    ) == (9, 7, 2)


def test_indexed_controller_binds_domain_and_forwarding_groups():
    network = Network(("A", "B"), (0, 0), (1, 1), (3, 1), (1, 1))
    edges = (DirectedLink(0, 0), DirectedLink(1, 0))
    groups = tuple(
        ControllerGroup(share=share, children=(t3api.ControllerGroup(edge=edge),))
        for edge, share in zip(edges, (3, 1), strict=True)
    )
    controller = WCMPController(
        scope="group",
        igp_domain=(0,),
        bgp_edge=(1,),
        forwarding_groups=(ForwardingGroup(0, groups),),
    )
    demand = Demand(
        "d",
        4,
        flow(),
        forwarding=ForwardingModel(controller),
    )
    prepared = prepare(network, demands={"r": (demand,)}, units=_ONE)
    other = prepare(
        prepared.network, units=UnitsSettings(prepared.q), demands={"late": (demand,)}
    )
    for bound, name in ((prepared, "r"), (other, "late")):
        roster = bound.rosters[name]
        (table,) = roster.controller_tables
        assert table.destination == "B"
        (router,) = table.programmed
        assert router.router == "A"
        assert [(member.edge, member.weight) for member in router.members] == [
            (edges[0], 3),
            (edges[1], 1),
        ]
        assert delivered(bound, roster) == 4


def test_forwarding_names_are_local_to_each_indexed_demand():
    network = Network(("A", "B"), (0, 0), (1, 1), (3, 7), (1, 1))

    def pinned(index):
        return ForwardingModel(
            PinnedRoutes(("r",)),
            routes={"r": RouteSpec(links=(index,), head=0)},
        )

    demands = (
        Demand("d1", 10, flow(), forwarding=declared(pinned(0))),
        Demand("d2", 10, flow(), forwarding=declared(pinned(1))),
    )
    prepared = prepare(network, demands={"r": demands}, units=_ONE)
    assert delivered(prepared, "r") == 10
    assert (
        delivered(
            prepare(
                prepared.network,
                units=UnitsSettings(prepared.q),
                demands={"late": demands},
            ),
            "late",
        )
        == 10
    )
    answer = PlacementQuery("r").run(prepared, outputs=t3api.Outputs(edge_flows=True))
    assert answer.outputs.edge_flows.links.tolist() == [
        [[[3, 0], [0, 0]], [[0, 0], [7, 0]]]
    ]


def test_shortest_paths_weight_names_are_local_to_each_model():
    network = Network(("A", "B"), (0, 0), (1, 1), (2, 10), (1, 1))
    routing = ShortestPaths(allocation="weighted", edge_weights="chosen")
    demands = tuple(
        Demand(
            f"d{index}",
            1,
            flow(),
            forwarding=ForwardingModel(
                routing,
                weights={
                    "chosen": tuple(
                        (DirectedLink(link, 0), int(link == index)) for link in range(2)
                    )
                },
            ),
        )
        for index in range(2)
    )
    prepared = prepare(network, demands={"weighted": demands}, units=_ONE)
    answer = PlacementQuery("weighted").run(
        prepared, outputs=t3api.Outputs(edge_flows=True)
    )
    assert answer.delivered.tolist() == [[1, 1]]
    assert answer.outputs.edge_flows.links[0, :, :, 0].tolist() == [[1, 0], [0, 1]]

    bad = replace(demands[0], forwarding=ForwardingModel(routing))
    with pytest.raises(InputError) as refusal:
        prepare(
            prepared.network,
            units=UnitsSettings(prepared.q),
            demands={"missing": (bad,)},
        )
    assert refusal.value.path == (
        "demands",
        "missing",
        0,
        "forwarding",
        "routing",
        "edge_weights",
    )
    assert refusal.value.reason == "unknown weights"


def test_direct_preparation_and_bind_report_the_bad_support():
    network = line()

    def support(last):
        return Demand(
            "d",
            2,
            flow(),
            forwarding=ForwardingModel(
                PinnedRoutes(("r",)),
                routes={"r": RouteSpec(support="d.ag", head=0)},
                supports={"d.ag": (DirectedLink(0, 0), last)},
            ),
        )

    prepared = prepare(network, units=_ONE)
    good = Demand(
        "good", 2, flow(), forwarding=t3api.ForwardingModel(t3api.ShortestPaths())
    )
    for invalid, reason in (
        (DirectedLink(0, 1), "contain a cycle"),
        (DirectedLink(0, 0), "duplicate support edge"),
        (DirectedLink(1, 0), "unknown link"),
    ):
        for attempt in (
            lambda invalid=invalid: prepare(
                network, demands={"test": (support(invalid),)}
            ),
            lambda invalid=invalid: prepare(
                prepared.network,
                units=UnitsSettings(prepared.q),
                demands={"test": (support(invalid),)},
            ),
        ):
            with pytest.raises(InputError, match=reason) as report:
                attempt()
            root = (
                "demands",
                "test",
                0,
                "forwarding",
                "supports",
                "d.ag",
            )
            assert report.value.path == (
                (*root, 1, "link") if invalid.link == 1 else root
            )
    assert (
        delivered(
            prepare(
                prepared.network,
                units=UnitsSettings(prepared.q),
                demands={"test": (good,)},
            ),
            "test",
        )
        == 2
    )
