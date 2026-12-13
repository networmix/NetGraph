"""Labelled service remains comparable through stock backbone renames."""

import json
from fractions import Fraction
from pathlib import Path

import ngraph as ng
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.prepared import prepare as ng_prepare


def test_stock_backbone_fitted_amounts_survive_demand_and_node_renames():
    fixture = json.loads(Path(__file__).with_name("backbone-fixture.json").read_text())
    links = fixture["links"]
    original = tuple(
        sorted({name for left, right, *_ in links for name in (left, right)})
    )
    models = (
        ng.ForwardingModel(ng.ShortestPaths()),
        ng.Mesh("te", 16, ng.CentralizedTE("optimized")),
    )
    for model in models:
        counted = isinstance(model, ng.Mesh)
        measured = []
        for rename_demand, rename_nodes in (
            (False, False),
            (True, False),
            (False, True),
        ):
            order = tuple(reversed(original)) if rename_nodes else original
            index = {name: i for i, name in enumerate(order)}
            names = (
                tuple(f"renamed[{i}]" for i in range(len(order)))
                if rename_nodes
                else order
            )
            net = Network(
                names,
                tuple(index[row[0]] for row in links),
                tuple(index[row[1]] for row in links),
                tuple(row[2] for row in links),
                tuple(row[3] for row in links),
            )
            pairs = {}
            rows = []
            for i, (name, amount, priority, shape) in enumerate(fixture["demands"]):
                (leaf,) = shape["split"]
                identity = f"d[{6 - i}]" if rename_demand else name
                pairs[identity] = name
                rows.append(
                    Demand(
                        identity,
                        amount,
                        ng.Flow(
                            tuple(index[n] for n in leaf["sources"]),
                            tuple(index[n] for n in leaf["targets"]),
                        ),
                        model,
                        priority,
                    )
                )
            if rename_demand:
                rows.reverse()
            bound = ng_prepare(net, demands={"d": rows}, units=UnitsSettings(1))
            cases = (ng.Case(), ng.Case(links=(0,)))
            # Keep the stock 15,000-unit asks. Equal-cost splits on four
            # 3,200-unit legs cap service at 12,800. The first cut clips the
            # shared ECMP service of the first four directions to 12,000.
            actual = PlacementQuery("d", Fraction(1)).run(
                bound, cases=cases, workers=1, outputs=ng.Outputs(edge_flows=counted)
            )
            assert actual.reference.tolist() == [15000] * 6
            if counted and not rename_nodes:
                # After the cut, the independent layouts put two LSPs per
                # affected row on the same 2,000-unit access link, two rows
                # in each direction. 500 per LSP gives 8,000 on each set of
                # sixteen. The realised split is not a general upper bound.
                access = actual.outputs.edge_flows.links[1, :, 56].sum(axis=1)
                assert {
                    pairs[row.demand]: access[i] for i, row in enumerate(actual.rows)
                } == {
                    item[0]: 1000 if i < 4 else 0
                    for i, item in enumerate(fixture["demands"])
                }
            measured.append(
                {
                    pairs[row.demand]: tuple(actual.delivered[:, i])
                    for i, row in enumerate(actual.rows)
                }
            )
        assert measured[0] == measured[1] == measured[2]
        assert measured[0] == {
            demand[0]: (
                12800,
                (8000 if counted else 12000) if i < 4 else 12800,
            )
            for i, demand in enumerate(fixture["demands"])
        }
