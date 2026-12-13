"""Run model questions and publish their attached answers."""

from collections.abc import Callable, Collection, Iterator
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from importlib.metadata import version
from json import dump
from typing import TextIO

from netlab_model import (
    Answer,
    Model,
    ask,
    attach,
    project_answers,
    question_dependencies,
)

from ngraph import __version__
from ngraph.analysis.flow_results import _DEFAULT_OUTPUTS, Outputs
from ngraph.frontend import run

_Hook = Callable[[str, str], AbstractContextManager]


def execute(
    model: Model,
    entries: tuple[str, ...],
    *,
    output: TextIO | None,
    outputs: Outputs = _DEFAULT_OUTPUTS,
    delay_questions: Collection[str] | None = None,
    hook: _Hook | None = None,
    workers: int | None = None,
) -> None:
    needed = {
        name for sources in question_dependencies(model).values() for name in sources
    }
    known: dict[str, Answer] = {}
    versions: dict[str, str] = {}
    without_delay = (
        replace(outputs, delay_distribution=False)
        if delay_questions is not None
        else outputs
    )

    def answers() -> Iterator[Answer]:
        for name in entries:
            with nullcontext() if hook is None else hook(name, "question"):
                request = ask(model, name, answers=known)
                result = run(
                    request,
                    evidence=output is not None,
                    outputs=(
                        without_delay
                        if delay_questions is not None and name not in delay_questions
                        else outputs
                    ),
                    workers=workers,
                )
                answer = attach(model, request, result)
                if name in needed:
                    known[name] = answer
                if request.solver == "netgraph" and output is not None and not versions:
                    versions["ngraph"] = __version__
                    versions["netgraph-core"] = version("netgraph-core")
            yield answer

    if output is None:
        for _ in answers():
            pass
    else:
        attached = tuple(answers())
        document = project_answers(model, attached, versions=versions)
        dump(
            document, output, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
        output.write("\n")
