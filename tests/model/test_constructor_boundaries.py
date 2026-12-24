from fractions import Fraction

import pytest

import ngraph as ng
from ngraph import DirectedLink, InputTypeError


def test_fractional_share_reads_exact_numeric_values():
    edge = DirectedLink(0, 0)
    with pytest.raises(InputTypeError) as error:
        ng.ControllerGroup("5/2", edge)
    assert error.value.path == ("share",) and error.value.value == "5/2"
    assert ng.ControllerGroup(2.5, edge).share == Fraction(5, 2)
    assert ng.ControllerGroup(Fraction(5, 2), edge).share == Fraction(5, 2)
    assert ng.ControllerGroup(0.3, edge).share == Fraction(5404319552844595, 2**54)
