# Command line

`ngraph inspect` shows what a model contains, and `ngraph run` answers its
questions. Both take `--library FILE` for shared definitions, once for each
file. `python -m ngraph` runs the same command with a Python interpreter of
your choice. The examples use [`model.yaml` from the
tutorial](../getting-started/tutorial.md).

## Inspect

```bash
ngraph inspect model.yaml --detail
```

The report shows the hierarchy of the network, statistics, installed
equipment, cost, power and questions. `--detail` adds tables of nodes and
links and the endpoints that each demand selects. The command does not check
whether the hardware fits together.

## Run

`ngraph run model.yaml` answers all questions and writes `model.answers.json`
in the current directory. To answer some of them, repeat `--question NAME`.
Questions that a selected one depends on are added and run first. Otherwise
questions run in the order of their model addresses.

```bash
ngraph run model.yaml --question unrestricted -r analysis.json
ngraph run model.yaml --question unrestricted -r -
```

The first command saves the answer in `analysis.json`, and the second writes
the same JSON to standard output. `-r` is short for `--results`. With
`--no-results` the questions run and no answers are written.

The answers file is replaced in one step after all questions have succeeded.
If NetGraph refuses the model or a question, an existing file stays as it was,
no directory is created and nothing goes to standard output. Time questions of
the type `loss_over_time` need a simulator. If one of them is selected,
NetGraph names it and stops before it answers any question, so select the
others with `--question`.

## Choose extra results

```bash
ngraph run --help
```

The help lists all optional readings. These are the most common ones:

| To see | Use |
| --- | --- |
| Traffic on each link and direction, for each placement row or `max_flow` pair | `--edge-flows` |
| Loads by domain or mesh, for a placement or at the scale that a search found | `--loads` (for `max_flow`, use `--edge-flows`) |
| Delivered units by path cost, or marginal costs for `max_flow` | `--cost-distribution` |
| Delivered units by one-way delay | `--delay-distribution` |

Except for `--delay-distribution`, an option applies to every question of the
run, including those that run only because another needs them. All of them
must therefore support it. Recorded tables include loads and flows by
direction without an option. Installed forwarding cannot be written to JSON,
but you can [keep it in Python](api.md#replay).

### Delay histograms

Without `--question`, `--delay-distribution` applies to all placements, and
there must be at least one. With `--question`, every named question must be a
placement, and questions added as dependencies run without the option. If
NetGraph cannot compute one of the histograms, the run fails, even if the
delay limit alone could be checked.

## Diagnostics and exit status

`--workers N` limits case processing to at most N threads. The default limit is
the CPU count. NetGraph can use fewer threads. For example, when all priorities
make short native calls per demand, one thread avoids repeated handoffs of the
Python interpreter lock.
`--profile time` reports for each question the elapsed time, the CPU time of
the process and the functions that took most time in the main thread.
`--profile memory` also reports the peak memory that Python traced. `-v` or
`--verbose` shows debug messages, and `--quiet` only warnings and errors. All
of these go to standard error.

| Exit status | Meaning |
| --- | --- |
| 0 | Success |
| 1 | Refused question, invalid model or I/O error |
| 2 | Invalid command-line arguments |
| 130 | Interrupted run |
