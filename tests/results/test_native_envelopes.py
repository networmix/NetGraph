"""Domain envelopes keep exact values and native ownership."""

from dataclasses import FrozenInstanceError
from fractions import Fraction

import pytest
from netlab_model import PlacementTotals

from ngraph.model._typed_network import Network
from ngraph.results import ExpansionAccounting, MaxScaleProbe


def test_package_import_uses_domain_models():
    network = Network(("a", "t"), (0,), (1,), (3,), (5,))
    assert tuple(network.node_names) == ("a", "t")
    assert tuple(zip(network.link_source, network.link_target, strict=True)) == (
        (0, 1),
    )


def test_compact_probe_and_exact_totals():
    total = PlacementTotals(
        2**65, 2**65 - 1, 1, 0, 0, 1, Fraction(2**65 - 1, 2**65), False
    )
    probe = MaxScaleProbe(0, Fraction(1), "infeasible", total, None, None)
    assert probe.totals.reference_request_units == 2**65
    assert probe.totals.delivery_ratio.denominator == 2**65
    assert not hasattr(probe, "rows") and not hasattr(probe, "accounting")
    with pytest.raises(FrozenInstanceError):
        probe.outcome = "feasible"
    assert (
        MaxScaleProbe(0, Fraction(1), "feasible", total, None, None).outcome
        == "feasible"
    )


def test_expansion_accounting_is_integer_data():
    value = ExpansionAccounting("set|0", 10, 9, 1, ())
    assert value.declared == value.resolved + value.discarded
