"""Errors that name the input they concern."""

from collections.abc import Callable
from fractions import Fraction
from typing import TypeAlias

InputPath: TypeAlias = tuple[str | int, ...]
"""The place of a value: an argument, then field names, keys and positions."""


def _clipped(text: str) -> str:
    return text if len(text) <= 60 else text[:57] + "..."


def shown(value: object) -> str:
    """Render a value in at most sixty characters."""
    return _clipped(repr(value))


def path_label(path: InputPath) -> str:
    """Render a path for a person, not for use as an input identity."""
    return "".join(
        f"[{part}]" if isinstance(part, int) else f".{part}" for part in path
    ).removeprefix(".")


def core_batch_case(error: ValueError | RuntimeError) -> tuple[int, str] | None:
    """Split the case position from a case-specific error of Core's batch."""
    header, separator, detail = str(error).partition(": ")
    if (
        separator
        and header.startswith("case ")
        and header[5:].isascii()
        and header[5:].isdecimal()
    ):
        return int(header[5:]), detail
    return None


class InputError(ValueError):
    """An invalid input, with its `path`, the `reason` and the `value` that was given."""

    _case_position: tuple[int | None, int] | None = None

    def __init__(self, path: InputPath, reason: str, value: object):
        self.path = path
        self.reason = reason
        self.value = value
        location = f"{path_label(path)}: " if path else ""
        super().__init__(f"{location}{reason}, got {self._got}")

    @property
    def _got(self) -> str:
        """The value as a message shows it, with a fraction as a number."""
        if isinstance(self.value, Fraction):
            return _clipped(str(self.value))
        return shown(self.value)

    def __reduce__(self) -> tuple[type["InputError"], tuple[object, ...]]:
        return type(self), (self.path, self.reason, self.value)


class InputTypeError(InputError, TypeError):
    """An input whose value has the wrong Python type."""

    @property
    def _got(self) -> str:
        """The value with its type, which is what the refusal is about."""
        return shown(self.value)


class _SubQuantumCapacityError(InputError):
    """A positive forwarding capacity cannot be represented at the chosen q."""

    def __init__(
        self, path: InputPath, value: object, q: Fraction, range_limited: bool = False
    ):
        self.q = q
        self.range_limited = range_limited
        super().__init__(
            path,
            f"capacity is below one unit of the quantum {q}; choose a finer resolution",
            value,
        )

    def __reduce__(self) -> tuple[type[InputError], tuple[object, ...]]:
        return type(self), (self.path, self.value, self.q, self.range_limited)


class _ForwardingRestrictionRefusal(InputError):
    """A forwarding declaration contradicts a hard routing restriction."""


class _MissingWeightRefusal(InputError):
    """A router splits over a next hop that its weight table does not list.

    A case and a study locate the refusal where the next hop depends on them.
    """

    def __init__(
        self,
        path: InputPath,
        router: str,
        link: str,
        value: object,
        case: int | None = None,
        study: int | None = None,
    ):
        self.router = router
        self.link = link
        self.case = case
        self.study = study
        where = "" if study is None else f"study {study}, "
        where += "" if case is None else f"case {case}: "
        super().__init__(
            path,
            f"{where}router {router!r} has weights but none for its next hop "
            f"{link!r}; write one, or 0",
            value,
        )

    def under(self, path: InputPath) -> "_MissingWeightRefusal":
        return _MissingWeightRefusal(
            (*path, *self.path),
            self.router,
            self.link,
            self.value,
            self.case,
            self.study,
        )

    def located(self, *, offset: int = 0, study: int | None = None):
        case = None if self.case is None else self.case + offset
        return _MissingWeightRefusal(
            self.path, self.router, self.link, self.value, case, study
        )

    def __reduce__(self) -> tuple[type[InputError], tuple[object, ...]]:
        return type(self), (
            self.path,
            self.router,
            self.link,
            self.value,
            self.case,
            self.study,
        )


class _PlacementCostRefusal(InputError):
    """A cost reading refused at a case position in its caller's batch."""

    def __init__(self, case: int, detail: str, study: int | None = None):
        self.case = case
        self.detail = detail
        self.study = study
        study_label = "" if study is None else f"study {study}, "
        super().__init__(
            ("outputs", "cost_distribution"),
            f"{study_label}case {case}: {detail}",
            True,
        )

    def located(self, *, offset: int = 0, study: int | None = None):
        return _PlacementCostRefusal(self.case + offset, self.detail, study)

    def __reduce__(self) -> tuple[type[InputError], tuple[object, ...]]:
        return type(self), (self.case, self.detail, self.study)


class _OutputRefusal(InputError):
    """A requested reading that the answer to a question has no place for."""

    def __init__(self, output: str, why: str, instead: str | None = None):
        self.output, self.why, self.instead = output, why, instead
        super().__init__(("outputs", output), self._claim() + self._use(str), True)

    def _claim(self, reading: str | None = None) -> str:
        """Say what is refused, without the reading's name if the path gives it."""
        name = "" if reading is None else f"{reading} "
        return f"cannot publish {name}{self.why}"

    def _use(self, spell: Callable[[str], str]) -> str:
        return "" if self.instead is None else f"; use {spell(self.instead)}"

    def text(self, spell: Callable[[str], str] = str) -> str:
        """Name the reading in the sentence, spelled as its reader asks for it."""
        return self._claim(spell(self.output)) + self._use(spell)

    def __reduce__(self) -> tuple[type[InputError], tuple[object, ...]]:
        return type(self), (self.output, self.why, self.instead)


class _NoReadingRefusal(_OutputRefusal):
    """A requested reading that the question named by `why` never has."""

    def _claim(self, reading: str | None = None) -> str:
        name = "such" if reading is None else reading
        return f"{self.why} has no {name} reading"


class _PlacementDelayRefusal(InputError):
    """A refused histogram, located at a case and a demand leaf."""

    def __init__(
        self,
        case: int,
        demand: str,
        kind: str,
        detail: str,
        study: int | None = None,
    ):
        self.case = case
        self.demand = demand
        self.kind = kind
        self.detail = detail
        self.study = study
        study_label = "" if study is None else f"study {study}, "
        super().__init__(
            ("outputs", "delay_distribution"),
            f"{study_label}case {case}: demand {demand!r}: {kind}: {detail}",
            True,
        )

    def located(
        self,
        *,
        offset: int = 0,
        study: int | None = None,
    ):
        return _PlacementDelayRefusal(
            self.case + offset,
            self.demand,
            self.kind,
            self.detail,
            self.study if study is None else study,
        )

    def __reduce__(self) -> tuple[type[InputError], tuple[object, ...]]:
        return type(self), (
            self.case,
            self.demand,
            self.kind,
            self.detail,
            self.study,
        )


class UnitRangeError(InputError):
    """An amount or a sum of capacities is too large to count in units of `q`.

    If the capacities of the network are too large together with the attachments
    of a question's source pools, the path is ``("demands", name)``.
    """

    def __init__(
        self, path: InputPath, reason: str, value: object, q: Fraction, units: int
    ):
        self.q = q
        self.units = units
        super().__init__(path, reason, value)

    def __reduce__(self) -> tuple[type["InputError"], tuple[object, ...]]:
        return type(self), (self.path, self.reason, self.value, self.q, self.units)


class _CapacitySumRangeError(UnitRangeError):
    """A graph's directed capacities do not fit together at this quantum."""
