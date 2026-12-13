"""Exact physical network statistics for inspection."""

from collections import Counter
from dataclasses import dataclass
from fractions import Fraction

from ngraph.utils.values import as_fraction


@dataclass(frozen=True, slots=True)
class _NetworkStats:
    node_count: int
    link_count: int
    total_capacity: Fraction
    mean_capacity: Fraction
    median_capacity: Fraction
    min_capacity: Fraction
    max_capacity: Fraction
    mean_cost: Fraction
    median_cost: Fraction
    min_cost: int
    max_cost: int
    mean_degree: Fraction
    median_degree: Fraction
    min_degree: int
    max_degree: int


def _statistics(nodes, links):
    """Summarize the chosen physical nodes and links."""
    capacities = []
    costs = []
    numerators: Counter[int] = Counter()
    degrees = dict.fromkeys(nodes, 0)
    for source, target, amounts, metrics in links:
        for capacity in amounts:
            capacities.append(capacity)
            numerator, denominator = capacity.as_integer_ratio()
            numerators[denominator] += numerator
        costs.extend(metrics)
        degrees[source] += 1
        degrees[target] += 1
    zero = Fraction(0)
    total = sum((Fraction(n, d) for d, n in numerators.items()), zero) / 2
    link_count = len(capacities) // 2
    capacities.sort()
    costs.sort()
    ordered_degrees = sorted(degrees.values())
    return _NetworkStats(
        len(degrees),
        link_count,
        total,
        total / link_count if link_count else zero,
        _middle(capacities),
        as_fraction(capacities[0]) if capacities else zero,
        as_fraction(capacities[-1]) if capacities else zero,
        Fraction(sum(costs), len(costs)) if costs else zero,
        _middle(costs),
        costs[0] if costs else 0,
        costs[-1] if costs else 0,
        Fraction(link_count * 2, len(degrees)) if degrees else zero,
        _middle(ordered_degrees),
        ordered_degrees[0] if degrees else 0,
        ordered_degrees[-1] if degrees else 0,
    )


def _middle(sorted_values) -> Fraction:
    if not sorted_values:
        return Fraction(0)
    size = len(sorted_values)
    return (
        as_fraction(sorted_values[(size - 1) // 2])
        + as_fraction(sorted_values[size // 2])
    ) / 2
