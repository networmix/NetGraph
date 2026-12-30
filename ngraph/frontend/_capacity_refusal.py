"""Locate sub-quantum capacity refusals in the model that supplied them."""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from fractions import Fraction
from typing import cast

from netlab_model import (
    BoundTable,
    Picked,
    Place,
    Refusal,
    Refused,
    Request,
    ValueColumn,
    cause_labels,
    number_text,
)

from ngraph._errors import _MissingWeightRefusal, _SubQuantumCapacityError
from ngraph.analysis.units import RESOLUTIONS
from ngraph.model._typed_network import DirectedLink
from ngraph.utils.values import Number, as_fraction


def _case_cause_text(request: Request, study_index: int, case: int) -> str:
    cases = request.studies[study_index].cases
    causes = cases.causes[case]
    inherited = (
        ()
        if request.base is None
        else tuple(cause for fault in request.base.causes for cause in fault.causes)
    )

    def describe(picks):
        return " and ".join(
            f"{effect} {element!r} in failure {name!r}"
            for (effect, _), (name, element) in zip(
                picks, cause_labels(request.model, picks), strict=True
            )
        )

    groups = []
    for indices, weight in cases.cause_weights[case]:
        if weight:
            picks = tuple(dict.fromkeys((*inherited, *(causes[i] for i in indices))))
            groups.append(describe(picks))
    groups = list(dict.fromkeys(groups))
    if len(groups) > 1:
        return " or ".join(f"[{group or 'no failure'}]" for group in groups)
    if groups:
        return groups[0]
    return describe(tuple(dict.fromkeys(inherited)))


def case_location(request: Request, study_index: int, case: int) -> str:
    where = f"question {request.question!r}, study {study_index}, case {case}"
    detail = _case_cause_text(request, study_index, case)
    return f"{where} ({detail})" if detail else where


def case_refusal(
    request: Request,
    study_index: int,
    case: int,
    refusal: Refused,
    *,
    located: bool = False,
) -> Refused:
    """Keep the original issue and add the request's case and authored cause."""
    if located:
        # Cost and delay readings already prefix their explanation with the case.
        question = f"question {request.question!r}"
        detail = _case_cause_text(request, study_index, case)
        issues = tuple(
            replace(
                issue,
                message=f"{question}, {issue.message}"
                + (f" ({detail})" if detail else ""),
            )
            for issue in refusal.refusals
        )
    else:
        where = case_location(request, study_index, case)
        issues = tuple(
            replace(issue, message=f"{where}: {issue.message}")
            for issue in refusal.refusals
        )
    result = Refused(issues)
    result.context = refusal.context
    return result


def _quantum_message(
    request: Request, value: Number, q: Fraction, *, range_limited: bool
) -> str:
    units = request.network.units
    if units.resolution == "auto":
        if range_limited:
            return (
                f"below one unit of the quantum {q} (auto coarsened it to fit the 2^62-unit range); "
                "a finer resolution would exceed the units range"
            )
        source = f"the quantum {q} that auto chose from precision {number_text(units.precision)}"
        alternative = ", or a smaller precision"
    elif units.inherited_quantum_description is not None:
        source = units.inherited_quantum_description
        alternative = " for the scale search"
    else:
        source = f"the quantum {q} (units.resolution)"
        alternative = ", or use auto"
    finer = next(
        (Fraction(candidate) for candidate in RESOLUTIONS if candidate <= value), None
    )
    if finer is None:
        hint = "even the smallest supported resolution is too coarse"
    else:
        number = number_text(finer)
        spelling = number if finer.denominator == 1 else f"{number} ({finer})"
        effective = number_text((as_fraction(value) // finer) * finer)
        hint = (
            f"write resolution: {spelling} or finer{alternative}; "
            f"at resolution {number} this capacity reads as {effective}"
        )
    return f"below one unit of {source}; {hint}"


def _capacity_place(
    request: Request, index: int, side: int
) -> tuple[Place, str | None]:
    model = request.model
    row = int(request.network.link_rows[index])
    ends = request.network.a if side == 0 else request.network.b
    sender = int(ends[index])
    written = model.links.column("capacity")
    if isinstance(written, ValueColumn) and isinstance(written.value_at(row), Mapping):
        return model.link_capacity_place(row, sender), model.nodes.addresses[sender]
    return model.place(int(written.place[row])), None


def _link(request: Request, index: int) -> tuple[str, str]:
    links = request.model.links
    row = int(request.network.link_rows[index])
    identity, address = links.identity(row), links.addresses[row]
    return identity, address if len(links.rows((address,))) == 1 else identity


def _subject(link: str, sender: str | None) -> str:
    return f"{link!r} from {sender!r}" if sender is not None else repr(link)


def written_capacity_refusal(
    request: Request, error: _SubQuantumCapacityError
) -> Refused:
    capacity = request.network.capacity
    index, side, value = min(
        (
            (i, j, amount)
            for i, directions in enumerate(
                zip(capacity.from_a.values(), capacity.from_b.values(), strict=True)
            )
            for j, amount in enumerate(directions)
            if amount is not None and amount > 0
        ),
        key=lambda item: item[2],
    )
    element, link = _link(request, index)
    place, sender = _capacity_place(request, index, side)
    message = (
        f"capacity {number_text(value)} on {_subject(link, sender)} is "
        f"{_quantum_message(request, value, error.q, range_limited=error.range_limited)}"
    )
    return Refused((Refusal("engine-refused", message, (place,), (element,)),))


def _failures(
    request: Request, causes: Sequence[Picked]
) -> tuple[tuple[str, ...], tuple[Place, ...]]:
    """Name the failures behind a case and where the model writes them."""
    model = request.model
    names = tuple(
        dict.fromkeys(cause[0].partition("/modes/[")[0] for _, cause in causes)
    )
    if not names:
        return (), ()
    marks = model.failures.column("address").place
    return names, tuple(model.place(int(marks[i])) for i in model.failures.rows(names))


def missing_weight_refusal(
    request: Request, error: _MissingWeightRefusal, table: Place
) -> Refused:
    """Name the router, the link and the case that makes it a next hop."""
    case, places = "", (table,)
    if error.case is not None:
        assert error.study is not None
        study = request.studies[error.study]
        causes = study.cases.causes[error.case]
        _, failures = _failures(request, causes)
        places = (table, *failures)
        down = ", ".join(
            repr(element) for _, element in cause_labels(request.model, causes[:3])
        )
        if len(causes) > 3:
            down += f" and {len(causes) - 3} more"
        tasks = ", ".join(
            f"{plan}: {target if isinstance(target, str) else target['link']}"
            + "".join(f" ({part})" for part in effect)
            for plan, _, target, *effect in request.states[study.state].tasks
        )
        case = f" with {down} failed" if down else " without failures"
        case += f" during {tasks}" if tasks else ""
    element, link = _link(request, cast(DirectedLink, error.value).link)
    message = (
        f"router {error.router!r} has weights but none for its next hop "
        f"{link!r}{case}. Write one, or 0"
    )
    return Refused((Refusal("rule-refused", message, places, (error.router, element)),))


def reduced_capacity_refusal(
    request: Request,
    error: _SubQuantumCapacityError,
    index: int,
    side: int,
    circuits: Sequence[tuple[int, int, int]],
    causes: Sequence[Picked],
    capture: BoundTable | None = None,
    *,
    range_limited: bool,
) -> Refused:
    model = request.model
    row = int(request.network.link_rows[index])
    element, link = _link(request, index)
    place, sender = _capacity_place(request, index, side)
    if capture is not None:
        case = f"capture {capture.name!r} leaves"
        places = (capture.circuit_place(),)
    else:
        names, failures = _failures(request, causes)
        places = failures or (place,)
        if len(names) == 1:
            case = f"failure {names[0]!r} leaves"
        elif names:
            case = f"the case with failures {', '.join(map(repr, names))} leaves"
        else:
            case = "the circuit cut leaves"
    count = sum(item.count for item in model.links.circuit_carriers(row))
    live = count - sum(down for wire, _, down in circuits if wire == row)
    capacity = request.network.capacity
    authored = (capacity.from_a, capacity.from_b)[side].value_at(index)
    value = cast(Number, error.value)
    message = (
        f"{case} {number_text(value)} on {_subject(link, sender)} "
        f"({live} of {count} circuits of {number_text(authored)}), "
        f"{_quantum_message(request, value, error.q, range_limited=range_limited)}"
    )
    return Refused((Refusal("engine-refused", message, places, (element,)),))
