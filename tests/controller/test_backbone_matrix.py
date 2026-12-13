"""Load the stock controller backbone fixture."""

import json
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

import ngraph as t3api
from ngraph import ControllerGroup, DirectedLink, Flow, ForwardingGroup, WCMPController
from ngraph.analysis.units import UnitsSettings
from ngraph.model.demand import Demand, Split, Unplaced
from tests.controller.helpers import network
from tests.prepared import prepare

PATH = Path(__file__).with_name("backbone-fixture.json")
OUTAGE = (
    "metro1/pop2/leaf/leaf15|metro1/dc1/dc/dc|0",
    "metro1/pop2/leaf/leaf1|metro1/dc1/dc/dc|0",
    "metro1/pop2/leaf/leaf5|metro1/dc1/dc/dc|0",
)


def backbone(scope, q=None):
    data = json.loads(PATH.read_text())
    physical = network(data["links"])
    names = physical.node_names
    by_name = {name: index for index, name in enumerate(names)}

    def flow(record):
        if "split" in record:
            return Split(tuple(flow(child) for child in record["split"]))
        if "unplaced" in record:
            return Unplaced(record["unplaced"])
        return Flow(
            tuple(by_name[name] for name in record["sources"]),
            tuple(by_name[name] for name in record["targets"]),
        )

    rosters = {
        "baseline_traffic_matrix": tuple(
            Demand(
                name,
                amount,
                flow(shape),
                t3api.ForwardingModel(t3api.ShortestPaths(allocation="weighted")),
                priority,
            )
            for name, amount, priority, shape in data["demands"]
        )
    }
    edge = tuple(index for index, name in enumerate(names) if "/dc1/" in name)
    igp = tuple(index for index in range(len(names)) if index not in edge)
    trees = {}
    if scope == "group":
        for router in edge:
            groups = {}
            for link_id, (src, dst) in enumerate(
                zip(physical.link_source, physical.link_target, strict=True)
            ):
                if router in (src, dst):
                    other = dst if src == router else src
                    groups.setdefault(names[other].split("/")[1], []).append(
                        DirectedLink(link_id, router)
                    )
            trees[names[router]] = ForwardingGroup(
                router,
                tuple(
                    ControllerGroup(
                        share=1,
                        children=tuple((t3api.ControllerGroup(1, e) for e in members)),
                    )
                    for _, members in sorted(groups.items())
                ),
            )
    controller = t3api.ForwardingModel(
        WCMPController(scope, igp, edge, tuple(trees.values()))
    )
    return prepare(
        physical,
        demands={
            name: tuple(replace(d, forwarding=controller) for d in demands)
            for name, demands in rosters.items()
        },
        units=UnitsSettings("auto" if q is None else q),
    )


def _check_backbone(scope, q, expected_q):
    import numpy as np

    from ngraph import Case, Outputs
    from ngraph.analysis.placement import PlacementQuery
    from tests.controller.helpers import physical_case

    prep = backbone(scope, q=q)
    assert prep.q == expected_q
    cut = physical_case(prep, links=OUTAGE)
    result = PlacementQuery("baseline_traffic_matrix", Fraction(27, 16)).run(
        prep,
        cases=(Case(), cut),
        outputs=Outputs(edge_flows=True, loads=True),
        workers=1,
    )
    flows = result.outputs.edge_flows.links
    assert np.array_equal(flows.sum(axis=1), result.outputs.loads)
    for i, case in enumerate((Case(), cut)):
        assert not flows[i, :, list(case.links), :].any()
        assert (
            flows[i].sum(axis=0)
            <= np.asarray(prep.network.link_capacity / prep.q, dtype=np.int64)
        ).all()
        for row, links, delivered in zip(
            result.rows, flows[i], result.delivered[i], strict=True
        ):
            balance = [0] * len(prep.network.node_names)
            for a, b, (u, v) in zip(
                prep.network.link_source, prep.network.link_target, links, strict=True
            ):
                balance[a] -= int(u) - int(v)
                balance[b] += int(u) - int(v)
            expected = [0] * len(balance)
            (source,), (target,) = row.flow.sources, row.flow.destinations
            expected[source], expected[target] = -int(delivered), int(delivered)
            assert balance == expected
    assert [int(x) * prep.q for x in result.delivered[0]] == [Fraction(50625, 2)] * 6
    if scope == "all_routers":
        assert [int(x) * prep.q for x in result.delivered[1]] == [
            23200,
            Fraction(50625, 2),
            23200,
            Fraction(50625, 2),
            23200,
            23200,
        ]


@pytest.mark.parametrize("scope", ["next_hop", "all_routers", "group"])
@pytest.mark.parametrize("q", [None, Fraction(1, 4096)])
def test_at_q_1_over_4096_the_matrix_matches_the_independent_prototype(scope, q):
    _check_backbone(scope, q, Fraction(1, 4096))


@pytest.mark.parametrize("scope", ["next_hop", "all_routers", "group"])
def test_at_declared_coarse_q_the_matrix_keeps_its_identities(scope):
    _check_backbone(scope, Fraction(1, 4), Fraction(1, 4))
