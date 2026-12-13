"""Command-line interface for NetGraph model files."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import stat
import sys
from contextlib import ExitStack, nullcontext
from io import TextIOWrapper
from pathlib import Path
from select import select
from tempfile import TemporaryFile, mkstemp

from ngraph.logging import set_global_log_level, setup_root_logger


def _result_mode(destination: Path) -> int:
    try:
        return stat.S_IMODE(destination.stat().st_mode)
    except FileNotFoundError:
        umask = os.umask(0)
        os.umask(umask)
        return 0o666 & ~umask


def _copy_stdout(output) -> None:
    stdout = sys.stdout
    fd = stdout.fileno() if stdout is sys.__stdout__ else None
    try:
        stdout.flush()
    except OSError:
        if fd is not None:
            # A failed flush can retain bytes. Discard them at shutdown so
            # Python cannot override the CLI's I/O failure status.
            with open(os.devnull, "wb") as sink:
                os.dup2(sink.fileno(), fd)
        raise

    # Keep the real stdout buffer empty while copying the document.
    stream = stdout.buffer
    for block in iter(lambda: output.read(65536), b""):
        pending = memoryview(block)
        while pending:
            try:
                count = stream.write(pending) if fd is None else os.write(fd, pending)
            except BlockingIOError:
                if fd is None:
                    raise
                select((), (fd,), ())
                continue
            if count is None or count <= 0:
                raise OSError("stdout write made no progress")
            pending = pending[count:]
    if fd is None:
        stream.flush()


def _run_output(execute, destination: Path | None, stdout: bool) -> None:
    if destination is None:
        if stdout:
            with TemporaryFile(mode="w+b") as output:
                with TextIOWrapper(output, encoding="utf-8", newline="") as formatted:
                    execute(formatted)
                    formatted.flush()
                    output.seek(0)
                    _copy_stdout(output)
        else:
            execute(None)
        return

    staging_directory = destination.parent
    while not staging_directory.exists():
        staging_directory = staging_directory.parent
    with ExitStack() as cleanup:
        mask = None
        # Unblock termination only once the staging file has a cleanup owner.
        if hasattr(signal, "pthread_sigmask"):
            mask = signal.pthread_sigmask(
                signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM}
            )
        try:
            fd, temporary = mkstemp(
                prefix=f".{destination.name}.", suffix=".tmp", dir=staging_directory
            )
            cleanup.callback(Path(temporary).unlink, missing_ok=True)
            output = cleanup.enter_context(
                os.fdopen(fd, "w", encoding="utf-8", newline="")
            )
        finally:
            if mask is not None:
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        execute(output)
        output.close()
        os.chmod(temporary, _result_mode(destination))
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(temporary, destination)


def _run(args: argparse.Namespace) -> None:
    from netlab_model import Place, Refusal, Refused, question_order, read_model

    from ngraph import InputError
    from ngraph.analysis.flow_results import Outputs
    from ngraph.frontend._answers import execute

    stdout = args.results == "-"
    destination = (
        None
        if args.no_results or stdout
        else Path(args.results or f"{args.model.stem}.answers.json")
    )
    from ngraph.profiling._profiler import _StepProfiler, _top_functions

    profiler = None

    question = ""

    def question_step(name, kind):
        nonlocal question
        question = name
        return nullcontext() if profiler is None else profiler.profile_step(name, kind)

    def answer(output):
        execute(
            model,
            entries,
            output=output,
            outputs=Outputs(
                **{
                    name: getattr(args, name)
                    for name in Outputs.__dataclass_fields__
                    if hasattr(args, name)
                }
            ),
            delay_questions=delay_questions,
            hook=question_step,
            workers=args.workers,
        )

    previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
    publication_error = None
    try:
        model = read_model(args.model, args.library)
        entries = question_order(model, args.question)
        table = model.questions
        questions = {name: row for row, name in enumerate(table.addresses)}
        kinds = table.column("type")
        for name in entries:
            if kinds.value_at(questions[name]) == "loss_over_time":
                print(
                    f"Question {name!r}: time questions run with `netlab run` "
                    "(with `netlab[sim]` installed).",
                    file=sys.stderr,
                )
                raise SystemExit(1)
        delay_questions = None
        if args.delay_distribution:
            if args.question:
                # question_order has already checked that each name selects one leaf.
                delay_questions = {
                    table.addresses[int(table.rows((name,))[0])]
                    for name in args.question
                }
            else:
                delay_questions = {
                    name
                    for name in entries
                    if kinds.value_at(questions[name]) == "placement"
                }
                if not delay_questions:
                    raise Refused(
                        (
                            Refusal(
                                "engine-refused",
                                "--delay-distribution requires at least one placement question",
                                (Place(str(args.model), key_path=("questions",)),),
                            ),
                        )
                    )
        if args.profile:
            profiler = _StepProfiler(track_memory=args.profile == "memory")
        _run_output(answer, destination, stdout)
    except InputError as error:
        if (
            len(error.path) != 2
            or error.path[0] != "outputs"
            or not error.reason.startswith("cannot publish ")
        ):
            raise
        publication_error = error
    finally:
        signal.signal(signal.SIGTERM, previous)
        if profiler is not None:
            print("QUESTION PROFILE", file=sys.stderr)
            for row in profiler.steps:
                print(
                    f"{row.step_name} ({row.step_type})  wall {row.wall_time:.3f}s  CPU {row.cpu_time:.3f}s",
                    file=sys.stderr,
                )
                if row.memory_peak is not None:
                    print(
                        f"  peak traced memory {int(row.memory_peak)} bytes",
                        file=sys.stderr,
                    )
                if row.cprofile_stats is not None:
                    for name, time, calls in _top_functions(row.cprofile_stats, 5):
                        print(f"  {time:.6f}s  {calls} calls  {name}", file=sys.stderr)

    if publication_error is not None:
        flag = str(publication_error.path[1]).replace("_", "-")
        reason = publication_error.reason.removeprefix("cannot publish ").replace(
            "use edge_flows", "use --edge-flows"
        )
        print(
            f"Question {question!r}: cannot publish --{flag} {reason}", file=sys.stderr
        )
        raise SystemExit(1)


def _logging_options(parser: argparse.ArgumentParser, default=None) -> None:
    level = parser.add_mutually_exclusive_group()
    level.add_argument(
        "-v",
        "--verbose",
        dest="level",
        action="store_const",
        const=logging.DEBUG,
        default=default,
        help="Show detailed diagnostics",
    )
    level.add_argument(
        "--quiet",
        dest="level",
        action="store_const",
        const=logging.WARNING,
        default=default,
        help="Show warnings and errors only",
    )


def _positive_workers(value: str) -> int:
    try:
        count = int(value)
    except ValueError:
        count = 0
    if count < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return count


def main(argv: list[str] | None = None) -> None:
    """Run the command line with the supplied arguments."""
    parser = argparse.ArgumentParser(
        prog="ngraph", description="Run and inspect NetLab network models."
    )
    _logging_options(parser, logging.INFO)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Answer a model's questions")
    inspect = commands.add_parser("inspect", help="Show a model's resolved structure")
    for command in (run, inspect):
        command.add_argument("model", type=Path, help="Model YAML file")
        command.allow_abbrev = False
        command.add_argument(
            "--library",
            type=Path,
            action="append",
            default=[],
            metavar="FILE",
            help="Read definitions from this library; may be repeated",
        )
        _logging_options(command, argparse.SUPPRESS)
    run.add_argument(
        "--question",
        action="append",
        default=[],
        metavar="NAME",
        help="Run a question and its dependencies",
    )
    for name, help_text in {
        "loads": "Keep aggregate directed loads",
        "edge_flows": "Keep directed flows per row",
        "residual": "Keep residual capacities",
        "edge_reservations": "Keep reservations by edge",
        "drops_by_edge": "Keep drops by edge",
        "calls": "Keep native call readings",
        "min_cut": "Keep minimum cuts",
        "saturated_boundary_edges": "Keep saturated boundary edges",
        "by_source": "Keep flows by source",
        "by_tunnel": "Keep flows by tunnel",
        "plan": "Keep tunnel plans",
        "cost": "Keep aggregate path costs",
        "cost_distribution": "Keep delivered units by path cost (capacity may report marginal costs)",
        "delay_distribution": "Keep delivered units by one-way path delay on placement questions",
        "forwarding": "Retain the installed forwarding during evaluation",
    }.items():
        run.add_argument(
            "--" + name.replace("_", "-"), action="store_true", help=help_text
        )
    results = run.add_mutually_exclusive_group()
    results.add_argument(
        "--results",
        "-r",
        metavar="FILE",
        help="Answers file (default: <model_stem>.answers.json); use - for stdout",
    )
    results.add_argument(
        "--no-results", action="store_true", help="Run without publishing answers"
    )
    run.add_argument(
        "--workers",
        type=_positive_workers,
        metavar="N",
        help="Limit engine work to N threads",
    )
    run.add_argument(
        "--profile",
        choices=("time", "memory"),
        help="Profile executed questions on stderr, optionally tracing memory",
    )
    inspect.add_argument(
        "--detail",
        "-d",
        action="store_true",
        help="Show node and link tables and resolved demand leaves",
    )

    arguments = sys.argv[1:] if argv is None else argv
    if not arguments:
        parser.print_help()
        raise SystemExit(0)
    args = parser.parse_args(arguments)
    setup_root_logger()
    set_global_log_level(args.level)
    from netlab_model import Refused

    try:
        if args.command == "run":
            _run(args)
        else:
            from ngraph.frontend._inspect import inspect as inspect_model

            print(inspect_model(args.model, args.library, args.detail))
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        raise SystemExit(130) from None
    except (OSError, Refused) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
