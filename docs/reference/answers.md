# Answers file

`ngraph run` writes a JSON document in NetLab-Model's answers format. Its
`read_answers` validates the file without loading the input model. With
NetLab-Model 0.4.1 the `schema` is `netlab-answers/6` if a case has
`cause_weights`, otherwise `netlab-answers/2`. NetLab-Model 0.4.0 writes
only version 2 of these answers and cannot open version 6. Answers with drawn
demand or `max_loss_ratio` use `netlab-answers/7`, which needs a NetLab-Model
that reads these fields.

## Read the tutorial results

Run the [tutorial model](../getting-started/tutorial.md) with directional
flows so you can check how the two links share traffic.

```bash
ngraph run model.yaml --edge-flows
```

```python
from netlab_model import read_answers

document = read_answers("model.answers.json")
answers = {item["question"]: item for item in document["answers"]}

def first_case(name):
    return answers[name]["result"]["studies"][0]["cases"][0]

placed = first_case("ecmp")["rows"][0]
pair = first_case("unrestricted")["pairs"][0]
for row in (placed, pair):
    links = row["edge_flows"]["links"]
    print(links["a-small"]["A"], links["b-large"]["A"], row["result"]["delivered_units"])
```

<!-- example: output -->

```text
2 2 4
2 10 12
```

Each line shows the counts sent from A on the small and large links, then
the total delivered. Here `q` is 1 Gb/s. For other models, multiply the
counts by the answer's `q` to get rates in `rate_unit`.

## Find a case

`provenance` records the model view digest and package versions. The
`answers` array lists questions in execution order, including prerequisites.
Each answer names its `question`, `type` and `solver`. Under `result.studies`,
choose a study by name and plan `state`, then a case by `index`.
A case lists failures (`down` and `drop`), circuit losses and their causes.
Different failures can leave the same network and share a case. `cause_weights`
then gives the share of each combination of causes in the case's `chance` or
`occurrences`. Its `causes` are indices into the case's list of causes.
Check for a failure diagnostic before reading measurements.

| Question or mode | Where to look in a measured case |
| --- | --- |
| Computed `placement` | `demands` for totals per demand, `rows` for individual flows, `scopes` for losses and requested loads by domain or mesh. |
| `max_flow` | `pairs` for independent endpoint pairs. |
| `max_scale` | `scale` and `history`, plus `rows` and `totals` for the winning placement, if any. |
| Recorded table | `table`, `digest_check`, `pairs`, `most_loaded_wires` and `edge_flows`. |

A placement with bounds includes `verdict` and `violations` on the answer.
A held verdict has an empty list. Each violation identifies the state,
study, case, bound, value and limit, plus the affected demand group or
direction where applicable. Placements without bounds omit both fields.

## Units report

Exact whole amounts are JSON integers. Fractions are reduced strings such
as `"3/2"`. Use `Fraction` from Python's `fractions` module to read either.
Fields ending in `_units` and the directional counts in `edge_flows` and
`residual` count quanta. The `loads` maps already give rates. A direction
identifies the link and sending node, with the receiving node when a link
address represents several wires. For placement, the case's `residual`
shows capacity left after all rows have run. Each independent maximum-flow
pair has its own residual.

For example, with `resolution: auto` in the tutorial, `q` is 1/2048 Gb/s.
With `--edge-flows --loads` on `ecmp`, each link carries 4096 units
from A in `edge_flows`. The same traffic appears as 2 Gb/s per link
in the `loads` map of the `net` domain under `scopes`.

For computed answers, `units_report.limited_by` explains the
[choice of quantum](../concepts.md#precision-and-the-choice-of-q).
Compare `q` with the `q_upper_bound` in each available bound
(`input_bound` and `split_bound`). When range forces a
coarser quantum, `range_limit` describes the failed finer choice.
`target_met` checks the precision bounds on inputs and splits. It does
not measure delivery error. In the tutorial it is false because the model
fixes `q` at 1, even though both capacities are exact multiples of 1.
Recorded-table replay reports `unavailable: engine_preparation` here.

## Optional readings

An empty cut is `[]`. A requested but inapplicable cut has an
`unavailable` reason. By default the writer omits optional readings such as cost histograms.

- For placement and the winning scale probe, `cost_distribution` groups
  delivered units by path cost. The `delivered_by_path_cost` bins are in
  cost order and sum to the row's delivery. A capacity pair can return a
  `marginal_curve` instead.
- With `max_delay`, the result gives `time_unit`, `delay_percentile` and
  `delay_bounds`. Each measured case lists `delay_within` in bound order.
  The `key` of a bound is its place in the written list.
  Its `within`, `delivered` and `offered` values count quanta. A case excluded
  from the verdict can carry a refusal reason in place of these counts.
- With [`--delay-distribution`](cli.md#delay-histograms), each measured
  placement row also gives `delivered_by_path_delay` bins with exact delays
  and `delivered_units`. A delay bound alone does not request bins.

## Check a scale result

`result.scale` combines the [case maxima](api.md#maximum-scale).
For each case, `history` lists the factors tried. `best_probe` indexes the
winning entry, or is `null` when there is no winner. Probe and placement totals exclude
traffic excused because its own endpoint failed. The winning placement
keeps the individual rows.

| `stop_reason` | Meaning |
| --- | --- |
| `up_to` | The largest allowed factor fits. |
| `resolution` | The next grid point fails to fit. |
| `offer_range` | The next offer exceeds the engine's numeric range. |
| `unbounded` | Every grid multiple fits. This case does not limit the answer. |

With no fit, the next grid point is the first positive multiple. To
establish a finite maximum, the search accounts for larger grid points up
to the capacity bound or `up_to`. It can skip points with the same rounded
offers as a higher rejected probe. An offer beyond the numeric range rules
out all larger factors.
