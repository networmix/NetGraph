"""Model cost keeps exact numbers and reports missing facts before an engine call."""

from fractions import Fraction

import pytest
from netlab_model import Refused, build_model, model_cost


@pytest.mark.parametrize(
    ("field", "value"), [("capex", 10), ("power", 5), ("power_max", 6)]
)
def test_cost_inventory_names_the_missing_fact(field, value):
    full = {"capex": 10, "power": 5, "power_max": 6}
    component = {k: v for k, v in full.items() if k != field}
    doc = {
        "components": {"Box": component},
        "network": {
            "nodes": {"device": {"hardware": {"component": "Box", "count": 2}}}
        },
    }
    with pytest.raises(Refused) as err:
        model_cost(build_model(doc))
    assert any(
        issue.rule == "missing-fact"
        and field in issue.message
        and "Box" in issue.message
        for issue in err.value.refusals
    )
    component[field] = value
    model = build_model(doc)
    cost = model_cost(model)
    assert (cost.capex, cost.power, cost.power_max) == (20, 10, 12)


def test_written_end_range_applies_to_each_wire() -> None:
    model = build_model(
        {
            "components": {
                "Box": {"capex": 100, "power": 5, "power_max": 6},
                "O": {"capex": 3, "power": 1, "power_max": 2},
                "Default": {"capex": 10, "power": 2, "power_max": 3},
            },
            "network": {
                "nodes": {
                    "A": {"hardware": {"component": "Box", "default_optic": "Default"}},
                    "B": {
                        "count": 2,
                        "hardware": {"component": "Box", "default_optic": "Default"},
                    },
                },
                "links": {
                    "l": {
                        "ends": ["A", "B[1..2]"],
                        "capacity": 1,
                        "hardware": {"B[1..2]": {"component": "O", "count": 0.5}},
                    }
                },
            },
        }
    )
    cost = model_cost(model)
    assert [
        (
            model.nodes.addresses[use.node],
            model.components.addresses[use.component],
            use.count,
            use.by,
        )
        for use in cost.installed
        if use.link is not None
    ] == [
        ("A", "Default", 1, "default_optic"),
        ("B[1]", "O", Fraction(1, 2), "hardware"),
        ("A", "Default", 1, "default_optic"),
        ("B[2]", "O", Fraction(1, 2), "hardware"),
    ]
    assert cost.capex == 323
    assert {row.level for row in cost.rows} == {0, 1}
