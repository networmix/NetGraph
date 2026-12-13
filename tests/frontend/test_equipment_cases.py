"""Check L-3 equipment and cost values across the NetGraph delivery boundary."""

from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from netlab_model import (
    Model,
    Refused,
    build_model,
    model_cost,
    read_model,
)


def _cost_observation(model: Model, spec: dict[str, Any]) -> None:
    if "missing" in spec:
        with pytest.raises(Refused) as failure:
            model_cost(model)
        issues = failure.value.refusals
        assert all(issue.rule == "missing-fact" for issue in issues)
        assert len(issues) == len(spec["missing"])
        for name, fact in spec["missing"]:
            assert any(
                issue.elements == (name,) and fact in issue.message for issue in issues
            )
        return
    cost = model_cost(model)

    def link(row: int | None) -> list[str] | None:
        if row is None:
            return None
        member, a, b = (
            model.links.column(key).value_at(row)
            for key in ("member", "end_a", "end_b")
        )
        return [cast(str, member), cast(str, a), cast(str, b)]

    nodes, components, physical = (
        model.nodes.addresses,
        model.components.addresses,
        model.physical.addresses,
    )

    def actual(key: str) -> Any:
        if key == "rows":
            return [
                [
                    r.level,
                    r.path,
                    r.platform_capex,
                    r.platform_power,
                    r.platform_power_max,
                    r.optics_capex,
                    r.optics_power,
                    r.optics_power_max,
                ]
                for r in cost.rows
            ]
        if key == "installed":
            return [
                [
                    nodes[r.node],
                    link(r.link),
                    components[r.component],
                    r.count,
                    r.bom_count,
                    r.by,
                ]
                for r in cost.installed
            ]
        if key == "apart":
            return [
                [
                    link(r.link),
                    nodes[r.node],
                    components[r.component],
                    r.count,
                    r.capex,
                    r.power,
                    r.power_max,
                ]
                for r in cost.apart
            ]
        if key == "physical":
            return [
                [physical[r.element], components[r.component], r.length, r.capex]
                for r in cost.physical
            ]
        assert key in {"capex", "power", "power_max"}
        return getattr(cost, key)

    def compare(value: Any, expected: Any) -> None:
        if isinstance(value, dict) and isinstance(expected, dict):
            seen, wanted = cast(dict[str, Any], value), cast(dict[str, Any], expected)
            assert wanted.keys() <= seen.keys()
            for key, item in wanted.items():
                compare(seen[key], item)
        elif isinstance(value, list) and isinstance(expected, list):
            observed_rows, expected_rows = (
                cast(list[Any], value),
                cast(list[Any], expected),
            )
            assert len(observed_rows) == len(expected_rows), (
                observed_rows,
                expected_rows,
            )
            for observed, expected_item in zip(
                observed_rows, expected_rows, strict=True
            ):
                compare(observed, expected_item)
        elif isinstance(value, (int, float, Fraction)) and not isinstance(value, bool):
            assert Fraction(str(value)) == Fraction(str(cast(object, expected))), (
                value,
                expected,
            )
        else:
            assert value == expected, (value, expected)

    for key, expected in spec.items():
        compare(actual(key), expected)


_CASES = yaml.safe_load(
    (Path(__file__).parent / "fixtures" / "cases-equipment.yaml").read_text()
)["cases"]


@pytest.mark.parametrize("case", _CASES, ids=lambda case: case["id"])
def test_equipment_case(case, tmp_path):
    (document,) = case["docs"]
    path = tmp_path / "model.yaml"
    path.write_text(document)
    for model in (read_model(path), build_model(yaml.safe_load(document))):
        for observation in case["expect"]:
            if "cost" in observation:
                _cost_observation(model, observation["cost"])
