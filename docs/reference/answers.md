# Answers file

`ngraph run` writes its answers as a JSON document in NetLab-Model's format
`netlab-answers/10`. `read_answers` validates such a file and does not need the
model it came from. It refuses files of other versions. To replace an older
file, run the questions again.

## Read the tutorial results

This example reads the flows of the [tutorial](../getting-started/tutorial.md)
on each link, which the file has only if you ran the model with
`--edge-flows`:

```bash
ngraph run model.yaml --edge-flows
```

```python
from netlab_model import read_answers, unfold_case

document = read_answers("model.answers.json")
answers = {item["question"]: item for item in document["answers"]}

def first_case(name):
    return answers[name]["result"]["studies"][0]["cases"][0]

placed = unfold_case(answers["ecmp"], 0, 0)["rows"][0]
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

Each line has the units that A sends on the small link and on the large one,
and the total delivered, first for `ecmp` and then for `unrestricted`. A unit
is the answer's `q`, here 1 Gb/s. For other models, multiply the counts by `q`
to get rates in `rate_unit`.

## Find a case

The document starts with `provenance`, which records the digest of the model's
resolved view and the versions of the packages. The array `answers` lists the
questions in the order in which they ran, including any prerequisite that
produced a separate answer. Each answer gives its `question`, `type` and `solver`.

The measurements are under `result.studies`. A study has a name and, for a
question about a maintenance plan, a `state`, and its cases are numbered by
`index`. A case lists what fails (`down` and `drop`), lost circuits and the
causes. If different failures leave the same network, they share one case.
`cause_weights` gives each combination's contribution to the case's `chance`
or `occurrences`. Its `causes` are zero-based positions in the case's list
of causes. The weights sum to the case's probability or occurrence count.
A case that could not be computed has a failure diagnostic in place of
measurements, so check for it first.

| Question or mode | Where to look in a measured case |
| --- | --- |
| Computed `placement` | `readings` for ordered whole columns and `scopes` for losses and requested loads by domain or mesh. `unfold_case` restores `demands` and `rows`. |
| `max_flow` | `pairs`, one for each pair of endpoints |
| `max_scale` | `scale` and `history`. If a factor fits, `rows`, `totals` and the requested loads in `scopes` describe the placement at the largest one |
| Recorded table | `table`, `digest_check`, `pairs`, `most_loaded_wires` and `edge_flows` |

`unfold_case` also gives `fullest` for a computed placement. The reading
identifies the link direction with the largest load-to-capacity ratio and
gives `load_units`, `capacity_units` and `ties`. If no direction has positive
capacity, `fullest` is JSON `null` (Python `None`).

The answer to a placement with limits also has `verdict` and `violations`.
Each violation gives the state, study, case, limit and measured value, and the
group of demands or the direction of a link that it concerns. The list is
empty if the verdict is `held`. Without limits, both fields are absent.

## Units report

Whole amounts are JSON integers and fractions are reduced strings such as
`"3/2"`. Python's `fractions.Fraction` reads both. Fields that end in `_units`
count units of `q`, and so do the counts in `edge_flows` and `residual`. The
`loads` maps already contain rates. In a map of directions, the keys are the
link and the node that sends, and also the node that receives if one link
address stands for several wires.

The tutorial with `resolution: auto` shows the difference. There `q` is 1/2048
Gb/s. If you run `ecmp` with `--edge-flows --loads`, `edge_flows` has 4096
units from A on each link, and `loads` of the domain `net` under `scopes` has
the same traffic as 2 Gb/s.

`residual` is the capacity that remains. A placement case has one, after all
of its traffic. In a `max_flow` case each pair has its own, because the pairs
are independent.

`units_report` explains how a computed answer got its
[quantum](../concepts.md#precision-and-the-choice-of-q). `limited_by` names
what determined it, and `input_bound` and `split_bound` each have a
`q_upper_bound` to compare with `q`. If the numeric range forced a coarser
quantum, `range_limit` describes the finer one that did not fit. `target_met`
says whether `q` is within both bounds. It does not measure the error of the
delivered traffic: in the tutorial it is false because the model sets `q` to
1, although both capacities are whole at that quantum. The answer of a
recorded table has `unavailable: engine_preparation` here.

## Optional readings

Computed placement records unrequested readings as `not_recorded`. In a
case returned by `unfold_case`, those readings are absent. A requested reading
that does not apply has an `unavailable` reason. An empty cut is written as `[]`.

- `cost_distribution` groups the delivered units of a placement, or of the
  placement at the largest scale, by path cost. The bins of
  `delivered_by_path_cost` are in the order of cost and add up to the delivery
  of the row. A pair of `max_flow` can have a `marginal_curve` instead.
- A question with `max_delay` gives `time_unit`, `delay_percentile` and
  `delay_bounds`. Each measured case then has `delay_within` in the order of
  the limits, where `key` is the position of a limit in the list that the
  question states. The fields `within`, `delivered` and `offered` count units.
  `within` is either an exact integer or two proven bounds, such as `[96, 97]`.
  Both ends of the interval give the same verdict. A violation based on a
  range gives the two shares of offered traffic that could have missed the
  limit in increasing order in `value`, such as `["1/98", "1/49"]`.
  A case that does not count for the verdict can have the reason of a refusal
  instead.
- [`--delay-distribution`](cli.md#delay-histograms) adds to each measured
  placement row the bins `delivered_by_path_delay`, with exact delays and
  `delivered_units`. A delay limit alone does not produce them.

## Check a scale result

`result.scale` combines the largest factors of the [cases that
count](api.md#maximum-scale). The `history` of each case lists the factors
that the search tried, and `best_probe` is the position of the largest one
that fits, or `null` if none does. The totals of a trial and of the final
placement leave out traffic that is excused because its own endpoint failed.
The rows of the final placement still include it.

`stop_reason` says why the search did not go further:

| `stop_reason` | Meaning |
| --- | --- |
| `up_to` | The largest allowed factor fits. |
| `resolution` | The next factor on the grid does not fit. |
| `offer_range` | The offer at the next factor exceeds the numeric range of the engine, which rules out all larger factors too. |
| `unbounded` | Every factor on the grid fits, so this case does not limit the answer. |

If no factor fits, the next one is the first positive multiple of the step. A
smaller factor can fail where a larger one fits, so before it reports a
maximum the search also accounts for the larger factors. The surviving
capacity at the demand endpoints sets a bound even when forwarding changes
with the offered traffic. With fixed routes and forwarding splits, the first
failed step can itself tighten that bound.

The reported `bound`, when present, proves that every larger step on the
grid fails to fit. A search that stops at `resolution` or `offer_range`
tests the step after the reported maximum. It covers any remaining steps up
to `bound` or `up_to` by testing them or matching their rounded offers to an
already rejected trial.
