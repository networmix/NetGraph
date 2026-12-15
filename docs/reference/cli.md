# Command line

Use `ngraph inspect` to check a model and `ngraph run` to answer questions.
Both accept repeated `--library FILE` options for shared definitions.
`python -m ngraph` runs the CLI with the selected Python interpreter.
The examples use [`model.yaml` from the tutorial](../getting-started/tutorial.md).

## Inspect

```bash
ngraph inspect model.yaml --detail
```

The report shows the network hierarchy, statistics, installed equipment,
cost, power and questions. `--detail` adds node and link tables and shows
which endpoints each demand selects. Inspection does not check hardware
compatibility.

## Run

By default, `ngraph run model.yaml` runs all questions and writes
`model.answers.json` in the current directory. Repeat `--question NAME` to
select a subset. NetGraph includes required answers, runs prerequisites
first and uses model address order among ready questions.

```bash
ngraph run model.yaml --question unrestricted -r analysis.json
ngraph run model.yaml --question unrestricted -r -
```

The first command saves the maximum-flow answer in `analysis.json`. The
second writes the same JSON to standard output. `-r` is short for
`--results`. Use `--no-results` to run without building an answers document.

NetGraph replaces the destination atomically after all selected questions
succeed and the document is encoded. A model refusal leaves an existing
file unchanged, creates no directories and writes no answers to stdout.

If the selection includes `loss_over_time`, NetGraph names the question
and stops before solving any of them. Select only static questions or use
`netlab run` with `netlab[sim]` installed for time questions.

## Choose extra results

```bash
ngraph run --help
```

Most output flags apply to the entire run, including prerequisites.
Choose flags that the [answers file](answers.md) supports for every selected
question.

| To see | Use |
| --- | --- |
| Directed traffic for each placement row or capacity pair | `--edge-flows` |
| Placement loads by domain or mesh | `--loads`. For `max_flow` or `max_scale`, use `--edge-flows` instead. |
| Delivered units by path cost, or marginal costs for capacity | `--cost-distribution` |
| Delivered units by one-way delay | `--delay-distribution` |

Recorded tables already include ranked wire loads and directional flows.
A raw forwarding installation cannot be written to JSON. Use
`--forwarding` with `--no-results` or [retain it in Python](api.md#placement-and-installed-forwarding).

### Delay histograms

With no `--question`, `--delay-distribution` applies to every placement and
requires at least one. With explicit names, each named question must be a
placement. Unnamed prerequisites run without this flag. If NetGraph cannot
compute a requested histogram, the run fails even when the delay bound
alone could be checked.

## Diagnostics and exit status

`--workers N` limits the engine to a positive number of worker threads.
The default uses the CPU count. `--profile time` writes wall time, process
CPU time and the busiest functions on the calling thread per question to stderr.
`--profile memory` also reports peak traced Python memory.
`-v` or `--verbose` selects debug logging, and `--quiet` selects warnings
and errors. Diagnostics go to stderr.

| Exit status | Meaning |
| --- | --- |
| 0 | Success |
| 1 | Refused question, invalid model or I/O error |
| 2 | Invalid command-line arguments |
| 130 | Interrupted run |
