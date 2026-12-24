# Model questions

Run the Python blocks in order in one session. The first example defines
a model that the next examples reuse. The [last example](#ties-follow-the-models-order)
uses a separate YAML file. For an existing model, see
[reading a file in Python](api.md#netlab-model-questions).

## Converged Open/R

With a Model version that accepts `routing: open_r`, write
`forwarding: {routing: open_r, admission: none}` in a single domain.
Model supplies the larger of the two ends' metrics after applying soft
drains on each end. NetGraph splits equally over all shortest paths,
including parallel links. A drained receiver costs more on its last link
without an extra charge at the address. For a cost of 1 in one direction
and 9 in the other, both directions cost 9. `shortest_paths` keeps 1 and
9. For convergence over time or BGP over Open/R, use NetLab-Sim.

## Ask, run and attach

A offers 8 Gb/s to B over two links. The cheaper link can carry only 2 Gb/s.
Centralized traffic engineering can send the rest over the wider link.
To see the split, ask for a histogram of delivered units by path cost.

```python
from netlab_model import ask, attach, build_model
from ngraph import Outputs, frontend

definition = {
    "units": {"resolution": 1, "time": "ms"},
    "network": {
        "nodes": {"A": {}, "B": {}},
        "links": {
            "cheap": {"ends": ["A", "B"], "capacity": 2, "metric": 1, "delay": 2},
            "wide": {"ends": ["A", "B"], "capacity": 10, "metric": 3, "delay": 8},
        },
    },
    "domains": {"net": {"nodes": "**", "forwarding": {
        "routing": "centralized_te", "source_allocation": "optimized",
    }}},
    "demands": {"traffic": {"source": "A", "destination": "B", "rate": 8}},
    "questions": {
        "computed": {"type": "placement", "demands": "traffic", "max_delay": 5},
        "scale": {"type": "max_scale", "demands": "traffic", "resolution": 0.25, "up_to": 1.5},
        "scaled": {"type": "placement", "demands": "traffic", "scale": "scale"},
    },
}
model = build_model(definition)
computed = ask(model, "computed")
path_costs = Outputs(cost_distribution=True)
result = frontend.run(computed, outputs=path_costs, evidence=True)
computed_answer = attach(model, computed, result)
assert result.q == 1
study = computed_answer.studies[0]
assert study.value("delivered", 0) == [8]
(row,) = study.output("cost_distribution", 0)
print([(bin_.cost, bin_.delivered_units) for bin_ in row.value.bins])
```

<!-- example: output -->

```text
[(1, 2), (3, 6)]
```

Each tuple is `(cost, delivered_units)`. In case 0 the network is healthy.
Two units take the path of cost 1 and six take the path of cost 3.
Here a unit is 1 Gb/s. The cheaper path takes 2 ms and the other takes
8 ms, so only two units meet the 5 ms delay limit.

```python
(counts,) = study.delay_within(0)
print(counts.within, counts.delivered, counts.offered)
```

<!-- example: output -->

```text
2 8 8
```

The [delay bound](api.md#path-delay) gives these counts without storing
a full delay histogram.

## Keep traffic off selected elements

Exclude `cheap` from the maximum-flow question. This leaves 10 Gb/s
on `wide`. When `wide` fails, the study reads zero. The healthy reference
still has 10 Gb/s because the exclusion applies there too.

```python
restricted = build_model({
    **definition,
    "failures": {"cut-wide": {"links": "wide"}},
    "questions": {
        "flow": {
            "type": "max_flow", "source": "A", "destination": "B",
            "exclude": "cheap", "failures": ["cut-wide"],
        },
    },
})
request = ask(restricted, "flow")
result = frontend.run(request)
(study,) = attach(restricted, request, result).studies
assert study.value("flow", 0) == [10]
assert study.value("flow", 1) == [0]
assert result.native.delivered.tolist() == [[10]]  # q = 1
```

To restrict only one demand in a placement, put
[`exclude` on that demand](api.md#per-demand-exclusions).

## Use a scale answer in placement

Return to the original model. The `scale` question tests multiples of
0.25 up to 1.5. At 1.5, the offer is 8 × 1.5 = 12 Gb/s, exactly the
combined capacity. Supply the attached answer by name to `scaled`.

```python
from fractions import Fraction

scale = ask(model, "scale")
factor = attach(model, scale, frontend.run(scale))
assert factor.scalar == Fraction(3, 2)

scaled = ask(model, "scaled", answers={"scale": factor})
answer = attach(model, scaled, frontend.run(scaled))
assert answer.studies[0].value("delivered", 0) == [12]
```

The dependent placement inherits both the factor and the bandwidth unit.
See [maximum scale](api.md#maximum-scale) for multiple cases and searches
without a finite answer.

## Draw uncertain demand

A demand can state a mean and a spread in place of one number. Each draw
is then a case of its own. With `traffic_matrix: forecast` the controller lays
its paths for the mean, here times a `headroom` of 1.5, and the drawn demand
arrives on them.

```python
from netlab_model import build_model

network = {
    "nodes": {"a": {}, "b": {}, "c": {}},
    "links": {
        "direct": {"ends": ["a", "b"], "capacity": 100},
        "first": {"ends": ["a", "c"], "capacity": 100},
        "second": {"ends": ["c", "b"], "capacity": 100},
    },
}
te = {"routing": "centralized_te", "traffic_matrix": "forecast", "headroom": 1.5}
uncertain = build_model({
    "units": {"rate": "Gb/s", "resolution": 1},
    "network": network,
    "domains": {"wan": {"nodes": "**", "forwarding": te}},
    "demands": {
        "load": {
            "source": "a",
            "destination": "b",
            "rate": 80,
            "scale": {"mean": 1, "distribution": "lognormal", "sigma": 0.3},
        }
    },
    "questions": {
        "risk": {
            "type": "placement",
            "demands": "load",
            "iterations": 100,
            "seed": 11,
            "max_loss_ratio": 0.01,
        }
    },
})
risk = ask(uncertain, "risk")
answer = attach(uncertain, risk, frontend.run(risk))
study = answer.studies[0]

# The paths for 80 x 1.5 = 120 are 100 on the direct link and 20 through c.
for case in range(101):
    (offered,), (delivered,) = study.value("offered", case), study.value("delivered", case)
    assert delivered == min(offered, 120)
assert answer.verdict == "violated"
```

Case 0 has the mean demand and is not a draw. A draw above 120 fills the direct
link, and admission control stops the growth on both paths because their
shares are fixed. With `traffic_matrix: measured` the controller lays new paths
for each draw, and this network then carries up to 200. See
[paths laid for a forecast](api.md#paths-laid-for-a-forecast).

## Replay a recorded table

This table routes traffic only over `cheap`. Its digest identifies the
model view it belongs to. `ask` checks the digest and resolves the capture
and target for each case in `request.replays`. Pass the request unchanged
to `frontend.run`.

```python
from netlab_model import view_digest

recorded = {
    "model": {"digest": view_digest(model), "producer": "example"},
    "forwarding": [
        {"node": "A", "domain": "net", "destination": "B", "next_hops": [{"link": "cheap"}]},
        {"node": "B", "domain": "net", "destination": "B", "action": "receive"},
    ],
}
replay_model = build_model({
    **definition,
    "results": {"saved": recorded},
    "questions": {
        "replay": {"type": "placement", "demands": "traffic", "forwarding": {"table": "saved"}},
    },
})
request = ask(replay_model, "replay")
plan = request.replays[0][0]
assert plan.table.digest == view_digest(replay_model)
result = frontend.run(request)
assert result.q == 1
replay = attach(replay_model, request, result)
assert replay.studies[0].value("delivered", 0) == [2]
```

The table delivers only 2 Gb/s. Replay keeps the recorded next hop even
though `wide` has spare capacity. See [replay readings](api.md#replay) for
the results available from a table.

## Publish from Python

The first run used `evidence=True` to retain the data needed to write
`computed_answer`. Pass the attached answer and package versions to
`project_answers`. NetLab-Model adds its own version and validates the
document.

```python
import json
from importlib.metadata import version
from pathlib import Path

from netlab_model import project_answers
from ngraph import __version__

document = project_answers(model, [computed_answer], versions={
    "ngraph": __version__, "netgraph-core": version("netgraph-core"),
})
Path("computed.answers.json").write_text(json.dumps(document) + "\n", encoding="utf-8")
```

Use the [answers file reference](answers.md) to read a saved document and
interpret its fields.

## Ties follow the model's order

When an equal split leaves extra units, the first next hops in model
address order get them. Names compare as text and counted indices as
numbers, so `hop[2]` comes before `hop[10]`. Parallel links to the same
next hop follow the link order shown by [detailed inspection](cli.md#inspect).

Save this model as `ties.yaml`:

```yaml
units: {resolution: 1}
network:
  nodes: {A: {}, B: {}, hop: {count: 10}}
  links:
    to-2: {ends: [A, 'hop[2]'], capacity: 2}
    from-2: {ends: ['hop[2]', B], capacity: 2}
    to-10: {ends: [A, 'hop[10]'], capacity: 10}
    from-10: {ends: ['hop[10]', B], capacity: 10}
domains:
  net: {nodes: "**", forwarding: {routing: shortest_paths}}
demands:
  five: {source: A, destination: B, rate: 5}
questions:
  place: {type: placement, demands: five}
```

An equal split of five would send three units through `hop[2]` and two
through `hop[10]`. The first path can carry only two, so admission stops
at four.

```python
from netlab_model import ask, attach, read_model
from ngraph import frontend

model = read_model("ties.yaml")
request = ask(model, "place")
answer = attach(model, request, frontend.run(request))
print(answer.studies[0].value("delivered", 0))
```

<!-- example: output -->

```text
[4]
```

Swap the capacities on the two paths. The odd unit still goes through
`hop[2]`, which can now carry it, so all five units arrive.
