"""One placement's load coverage, chosen across studies after loss accounting."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import NamedTuple

import netlab_model as nm
import numpy as np
from numpy.typing import NDArray

from ngraph._errors import InputError, InputTypeError
from ngraph.model._typed_network import _read_only
from ngraph.utils.values import integer


class LoadSelection(NamedTuple):
    """Cases to keep, comparison groups and candidates for the largest loss."""

    required: Sequence[int]
    groups: Sequence[int]
    candidates: Sequence[int]


@dataclass(frozen=True, slots=True, eq=False)
class SelectedResult(nm.Result[nm.ResultStudy]):
    """Placement with loads by study and local case number, in scope, link and direction order."""

    selected_loads: tuple[Mapping[int, NDArray[np.int64]], ...] = field(kw_only=True)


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


def from_dense(result, selection, outputs):
    """Use loads already computed on the ordinary path, including every tied maximum."""
    required, groups, candidates = selection
    losses = []
    maxima = {}
    for s in result.studies:
        for i, status in enumerate(s.status):
            j = len(losses)
            loss = (
                sum(map(int, s.offered[i])) - sum(map(int, s.delivered[i]))
                if status == "ok"
                else 0
            )
            losses.append(loss)
            if candidates[j]:
                maxima[groups[j]] = max(maxima.get(groups[j], 0), loss)
    maps = []
    studies = []
    offset = 0
    for s in result.studies:
        kept = {}
        for i, status in enumerate(s.status):
            j = i + offset
            if status == "ok" and (
                required[j]
                or (candidates[j] and losses[j] > 0 and losses[j] == maxima[groups[j]])
            ):
                kept[i] = _read_only(
                    np.stack((s.scope_from_a[i], s.scope_from_b[i]), axis=-1)
                )
        maps.append(kept)
        offset += len(s.status)
        if not outputs.loads and not outputs.edge_flows:
            s = replace(
                s,
                from_a=None,
                from_b=None,
                scope_from_a=None,
                scope_from_b=None,
                load_scopes=(),
            )
        studies.append(s)
    native = result.native
    if not outputs.loads:
        native = replace(
            native, outputs=replace(native.outputs, loads=None, scope_loads=None)
        )
    return selected(replace(result, studies=tuple(studies), native=native), maps)
