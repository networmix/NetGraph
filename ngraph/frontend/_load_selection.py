"""One placement's load coverage, chosen across studies after loss accounting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import NamedTuple

import netlab_model as nm
import numpy as np
from numpy.typing import NDArray

from ngraph._errors import InputError, InputTypeError
from ngraph.model._typed_network import _read_only
from ngraph.utils.values import integer


class LoadSelection(NamedTuple):
    """Choose which computed placement cases retain link loads.

    Supply one entry per case, ordered by study and then by case. `required`
    marks cases to retain when successful. Each integer in `groups` is in
    `[0, 2**63)`. `candidates` marks cases to compare within their group. Both
    masks accept booleans or 0 and 1. The comparison retains every successful
    candidate tied for the largest positive loss in its group.
    """

    required: Sequence[int]
    groups: Sequence[int]
    candidates: Sequence[int]


@dataclass(frozen=True, slots=True, eq=False)
class SelectedResult(nm.Result[nm.ResultStudy]):
    """Placement with retained loads keyed by local case number in each study.

    Each retained array is read-only and counts units of `q`. Its axes follow
    `request.scope_keys`, `request.network.link_rows` and the link's sending
    end, A then B.
    """

    selected_loads: tuple[Mapping[int, NDArray[np.int64]], ...] = field(
        default=(), kw_only=True
    )


def _entry(value, column, case):
    path = ("load_selection", column, case)
    if column != 1 and isinstance(value, (bool, np.bool_)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        raise InputTypeError(path, "expected an integer", value)
    return integer(value, path, maximum=(1 << 63) if column == 1 else 2)


def checked(request, selection):
    if selection is None:
        return None
    if request.type != "placement" or request.replays:
        raise InputError(
            ("load_selection",), "expected a computed placement", request.type
        )
    if not isinstance(selection, tuple) or len(selection) != 3:
        raise InputError(
            ("load_selection",), "expected required, groups and candidates", selection
        )
    count = sum(len(s.cases.causes) for s in request.studies)
    columns = []
    for i, values in enumerate(selection):
        if (
            not isinstance(values, (Sequence, np.ndarray))
            or isinstance(values, (str, bytes))
            or (isinstance(values, np.ndarray) and values.ndim != 1)
            or len(values) != count
        ):
            raise InputError(
                ("load_selection", i), "expected one value per case", values
            )
        columns.append([_entry(n, i, j) for j, n in enumerate(values)])
    return tuple(columns)


def selected(result, maps):
    return SelectedResult(
        result.token,
        result.q,
        result.studies,
        result.native,
        evidence=result.evidence,
        load_size_limit=result.load_size_limit,
        selected_loads=tuple(MappingProxyType(m) for m in maps),
    )


def from_batch(request, result, data, public, scopes, extra):
    """Expand only retained cases. Empty sparse lists still have coverage."""
    mapping = np.array([request.scope_keys.index(scope) for scope in scopes])
    indices = np.flatnonzero(data.kept[:, 0])
    values = np.zeros((len(indices), len(request.scope_keys), len(public)), np.int64)
    cases, scope, edge, units = data.loads.T
    values[np.searchsorted(indices, cases), mapping[scope], public[edge]] = units
    by_case = {
        i: _read_only(
            v.reshape((len(request.scope_keys), len(request.network.link_rows), 2))
        )
        for i, v in zip(indices.tolist(), values, strict=True)
    }
    maps = []
    start = extra
    for study in result.studies:
        maps.append(
            {
                j: by_case[start + j]
                for j in range(len(study.status))
                if start + j in by_case
            }
        )
        start += len(study.status)
    return selected(result, maps)


class Retained:
    """Keep the required readings and every tie at each group's positive maximum."""

    def __init__(self, selection, study_count):
        self._required, self._groups, self._candidates = selection
        self._maximum = {}
        self._winners = {}
        self.maps = tuple({} for _ in range(study_count))

    def considers(self, study, case, index, loss):
        group = self._groups[index]
        largest = self._maximum.get(group, 0)
        if self._candidates[index] and loss > 0 and loss >= largest:
            if loss > largest:
                for previous_study, previous_case, previous in self._winners.get(
                    group, ()
                ):
                    if not self._required[previous]:
                        del self.maps[previous_study][previous_case]
                self._winners[group] = []
                self._maximum[group] = loss
            self._winners[group].append((study, case, index))
            return True
        return bool(self._required[index])

    def keep(self, study, case, values):
        self.maps[study][case] = values


def from_full(result, selection):
    """Select from the already requested whole load arrays."""
    retained = Retained(selection, len(result.studies))
    offset = 0
    for study_index, study in enumerate(result.studies):
        for i, status in enumerate(study.status):
            if status == "ok":
                loss = sum(map(int, study.offered[i])) - sum(
                    map(int, study.delivered[i])
                )
                if retained.considers(study_index, i, offset + i, loss):
                    kept = _read_only(
                        np.stack(
                            (study.scope_from_a[i], study.scope_from_b[i]), axis=-1
                        )
                    )
                    retained.keep(study_index, i, kept)
        offset += len(study.status)
    return selected(result, retained.maps)
