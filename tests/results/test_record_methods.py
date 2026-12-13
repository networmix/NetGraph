"""Result records retain value behavior without redundant generated methods."""

import copy
import dataclasses
import inspect
import pickle
import subprocess
import sys
from fractions import Fraction

import pytest

from ngraph import results


def test_records_share_value_methods_and_keep_frozen_field_metadata():
    records = [
        kind
        for name, kind in vars(results).items()
        if not name.startswith("_")
        and isinstance(kind, type)
        and kind.__module__ == results.__name__
        and dataclasses.is_dataclass(kind)
    ]
    assert results.SplitCountConstraint in records
    for kind in records:
        assert kind.__dataclass_params__.frozen
        names = tuple(field.name for field in dataclasses.fields(kind))
        assert names == kind.__match_args__
        assert {"__eq__", "__repr__", "__hash__"}.isdisjoint(vars(kind))


def test_shared_record_values_copies_hashes_and_refusals():
    value = results.WeightApproximation(("x",), Fraction(1, 2))
    same = results.WeightApproximation(path=("x",), max_relative_error=Fraction(1, 2))
    assert value == same and value is not same
    assert value != results.WeightApproximation(("x",), Fraction(2, 3))
    assert value.__eq__((("x",), Fraction(1, 2))) is NotImplemented
    assert hash(value) == hash((("x",), Fraction(1, 2)))
    assert {value: "present"}[same] == "present"
    assert (
        repr(value)
        == "WeightApproximation(path=('x',), max_relative_error=Fraction(1, 2))"
    )
    assert dataclasses.asdict(value) == {
        "path": ("x",),
        "max_relative_error": Fraction(1, 2),
    }
    assert dataclasses.replace(
        value, max_relative_error=Fraction(2, 3)
    ).max_relative_error == Fraction(2, 3)
    for duplicate in (
        copy.copy(value),
        copy.deepcopy(value),
        pickle.loads(pickle.dumps(value)),
    ):
        assert duplicate == value and duplicate is not value
    with pytest.raises(dataclasses.FrozenInstanceError):
        value.max_relative_error = Fraction(2, 3)
    with pytest.raises(dataclasses.FrozenInstanceError):
        del value.max_relative_error
    with pytest.raises(dataclasses.FrozenInstanceError):
        value.other = 3
    with pytest.raises(TypeError):
        results.WeightApproximation(("x",))
    with pytest.raises(TypeError):
        results.WeightApproximation(("x",), Fraction(1, 2), unknown=True)
    state = results.CaseState([1, 2], None)
    with pytest.raises(TypeError):
        hash(state)
    assert (
        repr(state)
        == "CaseState(rows=[1, 2], totals=None, failure=None, dead_caps=None)"
    )


def test_expansion_leaf_pool_bookkeeping_does_not_change_its_value():
    endpoints = results.Endpoints(("S0", "S1"), ("T",))
    plain = results.ExpansionLeaf("d|0", 0, endpoints, None)
    pooled = dataclasses.replace(plain, _pooled=True)
    assert not plain._pooled and pooled._pooled
    assert pooled == plain
    assert hash(pooled) == hash(plain)
    assert pooled != dataclasses.replace(plain, order=1)


def test_generic_record_constructor():
    state = results.CaseState[int]((1, 2), None)
    assert state.rows == (1, 2)
    names = tuple(field.name for field in dataclasses.fields(results.CaseState))
    assert tuple(inspect.signature(results.CaseState).parameters) == names


def test_record_import_does_not_inspect_constructor_signatures():
    code = """
import dataclasses
import importlib
from unittest.mock import patch
import ngraph.results as results
generator = 'dataclasses._FuncBuilder.add_fn' if hasattr(dataclasses, '_FuncBuilder') else 'dataclasses._create_fn'
with patch('inspect.signature', side_effect=AssertionError('signature inspection at import')), patch(generator, side_effect=AssertionError('method generation at import')):
    importlib.reload(results)
assert results.WeightApproximation(("x",), 1).max_relative_error == 1
"""
    completed = subprocess.run(
        [sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=20
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize(
    "kind",
    [
        kind
        for name, kind in vars(results).items()
        if not name.startswith("_")
        and isinstance(kind, type)
        and kind.__module__ == results.__name__
        and dataclasses.is_dataclass(kind)
        and "__post_init__" not in vars(kind)
    ],
)
def test_static_constructor_assigns_each_declared_argument(kind):
    fields = dataclasses.fields(kind)
    values = {field.name: object() for field in fields}
    for value in (kind(**values), kind(*values.values())):
        assert all(getattr(value, name) is item for name, item in values.items())
        assert tuple(inspect.signature(kind).parameters) == tuple(values)
    for field in fields:
        parameter = inspect.signature(kind).parameters[field.name]
        if field.default is not dataclasses.MISSING:
            assert parameter.default == field.default
        else:
            assert parameter.default is inspect.Parameter.empty


def test_frozen_record_subclass_can_add_fields_but_cannot_edit_base_fields():
    class Derived(results.WeightApproximation):
        pass

    value = Derived(("x",), Fraction(1, 2))
    value.extra = 3
    assert value.extra == 3
    del value.extra
    assert not hasattr(value, "extra")
    with pytest.raises(dataclasses.FrozenInstanceError):
        value.max_relative_error = Fraction(2, 3)
    with pytest.raises(dataclasses.FrozenInstanceError):
        del value.max_relative_error
