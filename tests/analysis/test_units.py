"""Independent exact amount and declared-total arithmetic checks."""

from dataclasses import FrozenInstanceError
from fractions import Fraction

import numpy as np
import pytest

from ngraph import InputError
from ngraph.analysis.units import (
    RESOLUTIONS,
    UnitsSettings,
    capacity_units,
    required_units,
    split_units,
    validate_resolution,
)


def floor_capacity(value: float, q: float) -> int:
    amount = value.item() if isinstance(value, np.generic) else value
    exact = Fraction(amount) / Fraction(q)
    return exact.numerator // exact.denominator


@pytest.mark.parametrize(
    "value",
    [
        0,
        0.25,
        0.5,
        0.75,
        1.5,
        2.5,
        10.5,
        np.nextafter(1.0, 0),
        np.nextafter(1.0, 2),
        2**53 + 1,
        2**53 + 3,
        np.float32(0.1),
        np.int64(2**53 + 1),
        Fraction(31104, 3125),
    ],
)
@pytest.mark.parametrize("q", [1.0, 2**-32, 2**-12, 2**10, 2**32])
def test_exact_floor_capacity(value, q):
    expected = floor_capacity(value, q)
    if expected >= 2**62:
        with pytest.raises(ValueError, match="amount"):
            capacity_units(value, q, ("amount",))
        assert capacity_units(value, 1, ("amount",)) == floor_capacity(value, 1)
    elif expected == 0 and value > 0:
        with pytest.raises(InputError, match="below one unit"):
            capacity_units(value, q, ("amount",))
    else:
        assert capacity_units(value, q, ("amount",)) == expected


def test_scale_physical_before_quantization():
    with pytest.raises(InputError, match="below one unit"):
        capacity_units(0.375, 1, ("other",))
    assert required_units(0.25, 1, ("small",), scale=4) == 1
    assert required_units(0.375, 1, ("other",), scale=3) == 2
    assert required_units(Fraction(1, 4), 1, ("nominal",)) == 1
    assert required_units(0, 1, ("zero",)) == 0


def test_nested_total_split_and_zero_leaves():
    outer = split_units(10, 2)
    assert outer == (5, 5)
    assert split_units(outer[1], 3) == (2, 2, 1)
    assert outer[0] + sum(split_units(outer[1], 3)) == 10
    assert split_units(1, 2) == (1, 0)
    assert split_units(0, 4) == (0, 0, 0, 0)


@pytest.mark.parametrize("bad", [True, False, -1, float("nan"), float("inf"), "1"])
def test_physical_refusal_has_label_and_legal_control(bad):
    with pytest.raises(ValueError, match="labelled"):
        capacity_units(bad, 1, ("labelled",))
    assert capacity_units(1, 1, ("labelled",)) == 1


@pytest.mark.parametrize("bad", [True, 0, 3, 2**-33, 2**33, float("nan")])
def test_resolution_refusal_has_legal_control(bad):
    with pytest.raises(InputError) as error:
        UnitsSettings(resolution=bad)
    assert error.value.path == ("resolution",)
    assert UnitsSettings(resolution=2**-32).resolution == 2**-32


def test_resolution_domain_and_settings_immutability():
    assert len(RESOLUTIONS) == 65
    assert RESOLUTIONS[0] == 2**32
    assert RESOLUTIONS[-1] == 2**-32
    settings = UnitsSettings()
    with pytest.raises(FrozenInstanceError):
        settings.precision = 0.2
    assert UnitsSettings(precision=0.2).precision == 0.2


def test_resolution_membership_is_exact_before_conversion_to_float():
    for exponent in range(-32, 33):
        q = Fraction(2) ** exponent
        assert validate_resolution(q) == q
        nearby = q + Fraction(1, 2**100)
        assert float(nearby) == q
        with pytest.raises(InputError, match="power of two") as error:
            validate_resolution(nearby, ("units", "q"))
        assert error.value.path == ("units", "q")

    class Unhashable(Fraction):
        __hash__ = None

    assert validate_resolution(Unhashable(1, 8)) == 0.125


def test_scaled_and_unscaled_native_range_have_controls():
    with pytest.raises(ValueError, match="bound of the units domain"):
        required_units(1e308, 1, ("overflow",), scale=2)
    assert required_units(1, 1, ("overflow",), scale=2) == 2
    assert required_units(2**61 - 1, 1, ("edge",), scale=2) == 2**62 - 2
    with pytest.raises(ValueError, match="bound of the units domain"):
        required_units(2**61, 1, ("edge",), scale=2)
    with pytest.raises(ValueError, match="range-case"):
        capacity_units(float(2**62), 1, ("range-case",))
    assert capacity_units(float(2**61), 1, ("range-case",)) == 2**61
