"""Render an inspection of the model's resolved tables."""

from collections import defaultdict
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from fractions import Fraction
from pathlib import Path
from typing import cast

from netlab_model import (
    Model,
    ReferenceColumn,
    RequestNetwork,
    model_cost,
    question_order,
    read_model,
    resolved_network,
)

from ngraph.frontend._statistics import _statistics
from ngraph.utils.values import as_fraction


def _count(n: int, singular: str, plural: str | None = None) -> str:
    label = singular if n == 1 else plural or f"{singular}s"
    return f"{n} {label}"


def _decimal(value: int | float | Fraction) -> str:
    if isinstance(value, Fraction):
        if value.denominator == 1:
            return str(value.numerator)
        with localcontext(Context(prec=15, rounding=ROUND_HALF_EVEN)):
            decimal = Decimal(value.numerator) / Decimal(value.denominator)
            return format(decimal.normalize(), "g")
    if isinstance(value, int):
        return str(value)
    return format(value, ".15g")


def _hierarchy(model: Model, network: RequestNetwork) -> list[str]:
    nodes = model.nodes
    parents = cast(ReferenceColumn, nodes.column("holder")).targets
    ancestors: list[tuple[int, ...]] = []
    counts = defaultdict(int)
    internal: dict[int, tuple[int, Fraction]] = defaultdict(lambda: (0, Fraction()))
    external: dict[int, tuple[int, Fraction]] = defaultdict(lambda: (0, Fraction()))
    for parent in map(int, parents):
        ancestors.append((-1,) if parent < 0 else (*ancestors[parent], parent))
    for row in network.leaves:
        for holder in ancestors[int(row)]:
            counts[holder] += 1
    capacity = network.capacity
    for left, right, from_a, from_b in zip(
        network.a,
        network.b,
        capacity.from_a.values(),
        capacity.from_b.values(),
        strict=True,
    ):
        # The mean of the two directions, as in the network statistics.
        amount = (as_fraction(from_a) + as_fraction(from_b)) / 2
        a, b = set(ancestors[int(left)]), set(ancestors[int(right)])
        for table, holders in ((internal, a & b), (external, a ^ b)):
            for holder in holders:
                count, total = table[holder]
                table[holder] = count + 1, total + amount

    rows = []
    is_leaf = nodes.column("is_leaf")
    for row in (-1, *range(len(nodes))):
        if row >= 0 and is_leaf.value_at(row):
            continue
        name = "<root>" if row < 0 else nodes.addresses[row]
        indent = 2 if row < 0 else 2 + 2 * len(ancestors[row])
        i_count, i_capacity = internal[row]
        e_count, e_capacity = external[row]
        quantity = network.units.rate
        rows.append(
            f"{' ' * indent}{name}  {_count(counts[row], 'node')}  "
            f"{_count(i_count, 'internal link')}  {_decimal(i_capacity)} {quantity}  "
            f"{_count(e_count, 'external link')}  {_decimal(e_capacity)} {quantity}"
        )
    return rows


def _equipment(model: Model) -> list[str]:
    cost = model_cost(model)
    rows = []
    for use in cost.installed:
        destination = model.nodes.addresses[use.node]
        if use.link is not None:
            destination = f"{model.links.identity(use.link)} from {destination}"
        rows.append(
            f"  {destination}  {model.components.addresses[use.component]} × {_decimal(use.count)}"
        )
    for price in cost.physical:
        rows.append(
            f"  {model.physical.addresses[price.element]}  {model.components.addresses[price.component]}"
        )
    if not rows:
        return ["  No installed equipment"]

    def amount(*values) -> str:
        return _decimal(sum(values))

    rows.append(
        f"  Total  capex {amount(cost.capex)}  power {amount(cost.power)} W  max {amount(cost.power_max)} W"
    )
    for row in cost.rows:
        capex = amount(row.platform_capex, row.optics_capex)
        power = amount(row.platform_power, row.optics_power)
        maximum = amount(row.platform_power_max, row.optics_power_max)
        rows.append(
            f"  Level {row.level}  {row.path or '<root>'}  capex {capex}  power {power} W  max {maximum} W"
        )
    return rows


def inspect(
    path: Path,
    libraries: list[Path],
    detail: bool,
) -> str:
    model = read_model(path, libraries)
    order = question_order(model)
    network = resolved_network(model)
    wires = list(
        zip(
            network.link_rows,
            network.a,
            network.b,
            network.capacity.from_a.values(),
            network.metric.from_a.values(),
            network.capacity.from_b.values(),
            network.metric.from_b.values(),
            strict=True,
        )
    )
    rate = network.units.rate
    rows = [
        f"Model {path.name}",
        "Sections",
        f"  Nodes  {_count(len(network.leaves), 'leaf', 'leaves')}  "
        f"{_count(len(model.nodes) - len(network.leaves), 'holder')}",
        f"  Links  {_count(len(wires), 'wire')}",
    ]
    for name, table in model.tables().items():
        if name not in {"nodes", "links"} and len(table):
            rows.append(f"  {name.replace('_', ' ').capitalize()}  {len(table)}")
    rows.extend(("Hierarchy", *_hierarchy(model, network)))
    if detail:
        rows.append("Nodes")
        for node in map(int, network.leaves):
            rows.append(f"  {model.nodes.addresses[node]}")
        rows.append("Links")
        for row, a, b, cap_a, metric_a, cap_b, metric_b in wires:
            address = model.links.addresses[row]
            source, destination = model.nodes.addresses[a], model.nodes.addresses[b]
            capacity = (
                _decimal(cap_a)
                if cap_a == cap_b
                else f"{_decimal(cap_a)}/{_decimal(cap_b)}"
            )
            metric = (
                _decimal(metric_a)
                if metric_a == metric_b
                else f"{_decimal(metric_a)}/{_decimal(metric_b)}"
            )
            rows.append(
                f"  {address}  {source}  {destination}  {capacity} {rate}  metric {metric}"
            )
    rows.extend(("Equipment", *_equipment(model)))
    rows.append(
        "  Hardware checks are not performed. See Hardware checks in NetLab-Model's Deferred roadmap."
    )
    stats = _statistics(
        set(map(int, network.leaves)),
        (
            (
                int(a),
                int(b),
                (cap_a, cap_b),
                (int(metric_a), int(metric_b)),
            )
            for _, a, b, cap_a, metric_a, cap_b, metric_b in wires
        ),
    )
    rows.extend(
        (
            "Network statistics",
            f"  {_count(stats.node_count, 'node')}  {_count(stats.link_count, 'link')}  "
            f"{_decimal(stats.total_capacity)} {rate} link capacity",
            f"  Capacity min {_decimal(stats.min_capacity)}  mean {_decimal(stats.mean_capacity)}  median {_decimal(stats.median_capacity)}  max {_decimal(stats.max_capacity)} {rate}",
            f"  Metric min {_decimal(stats.min_cost)}  mean {_decimal(stats.mean_cost)}  median {_decimal(stats.median_cost)}  max {_decimal(stats.max_cost)}",
            f"  Degree min {_decimal(stats.min_degree)}  mean {_decimal(stats.mean_degree)}  median {_decimal(stats.median_degree)}  max {_decimal(stats.max_degree)}",
            "Questions",
        )
    )
    questions = {address: row for row, address in enumerate(model.questions.addresses)}
    for name in order:
        label = name
        position = questions[name]
        kind = model.questions.column("type").value_at(position)
        demand_rows = model.questions.relation("demands").targets_at(position)
        demands = model.demands.address(demand_rows)
        if kind == "max_flow":
            ends = [
                ", ".join(
                    model.nodes.address(
                        model.questions.relation(end).targets_at(position)
                    )
                )
                for end in ("source", "destination")
            ]
            label += f"  {kind}  {' → '.join(ends)}"
        else:
            label += f"  {kind}"
        if demands:
            label += f"  demands {', '.join(demands)}"
        scale = model.questions.effective_at("scale", position)
        if scale is not None:
            label += f"  scale {scale[0]}"
        rows.append(f"  {label}")
        if detail:
            for demand, row in zip(demands, demand_rows, strict=True):
                ends = [
                    ", ".join(
                        model.nodes.address(
                            model.demands.relation(end).targets_at(int(row))
                        )
                    )
                    for end in ("source", "destination")
                ]
                rows.append(f"    {demand}  {' → '.join(ends)}")
    return "\n".join(rows)
