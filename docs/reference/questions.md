# Model questions

This page shows model questions in Python, from a first placement to the
replay of a recorded forwarding table. Run its Python blocks in order in one
session, because later examples reuse the model of the first. The [example on
ties](#ties-follow-the-models-order) reads a YAML file. The [Python
API](api.md) page explains the readings in detail.

## Ask, run and attach

A offers 8 Gb/s to B over two links, and the cheaper one can carry only 2
Gb/s. Centralized traffic engineering can send the rest over the wider link.
Three calls answer a question: `ask` resolves it against the model,
`frontend.run` computes it, and `attach` returns the results under the
addresses of the model. This example also asks for a histogram of the
delivered units by path cost, which shows the split.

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

Case 0 is the healthy network. Each pair in the output is a path cost and the
number of units delivered at that cost, where a unit is 1 Gb/s: two units take
the path of cost 1 and six the path of cost 3.

The question also sets `max_delay: 5`. The cheaper path takes 2 ms and the
other 8 ms, so only two of the eight units arrive within 5 ms:

```python
(counts,) = study.delay_within(0)
print(counts.within, counts.delivered, counts.offered)
```

<!-- example: output -->

```text
2 8 8
```

A [delay limit](api.md#path-delay) gives these counts without a histogram of
all delays.

## Keep traffic off selected elements

With `exclude: cheap`, a maximum-flow question may use only `wide`, also in
the healthy case 0. When the failure takes `wide` down, nothing is left:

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
```

In a placement you can restrict a single demand with [`exclude` on that
demand](api.md#per-demand-exclusions).

## Use a scale answer in placement

The question `scale` of the first model tests multiples of 0.25 up to 1.5. At
1.5 the offer is 8 × 1.5 = 12 Gb/s, which is exactly the capacity of both
links together. The placement `scaled` takes its factor from this answer, so
pass the attached answer to `ask` under the name of its question:

```python
from fractions import Fraction

scale = ask(model, "scale")
factor = attach(model, scale, frontend.run(scale))
assert factor.scalar == Fraction(3, 2)

scaled = ask(model, "scaled", answers={"scale": factor})
answer = attach(model, scaled, frontend.run(scaled))
assert answer.studies[0].value("delivered", 0) == [12]
```

The dependent placement uses the bandwidth unit of the scale answer as well as
its factor. [Maximum scale](api.md#maximum-scale) covers questions with
several cases and searches without a finite answer.

## Draw uncertain demand

A demand can state a mean and a spread, in which case the question draws
values from that distribution and each draw is a case of its own. With
`traffic_matrix: forecast` the controller computes its paths for the mean
demand times `headroom`, here 1.5, and the drawn demand is then sent over
these paths.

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

Case 0 has the mean demand and does not count as a draw. A draw above 120
fills the direct link. The path through `c` still has room, but the shares of
the two paths are fixed, so admission control stops the demand on both. With
`traffic_matrix: measured` the controller would compute new paths for each
draw, and this network would carry up to 200. The rules are under [paths laid
for a forecast](api.md#paths-laid-for-a-forecast).

## Replay a recorded table

A model can contain a forwarding table recorded elsewhere, and a placement can
send its demands through that table instead of computing routes. This table
routes traffic over `cheap` only. The digest in it identifies the network it
was recorded on. `ask` checks the digest and prepares the replay of each case
in `request.replays`, and `frontend.run` takes the request like any other:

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

Only 2 Gb/s arrive although `wide` has spare capacity, because a replay keeps
the recorded next hop. A table supports fewer [readings](api.md#replay) than a
computed placement.

## Publish from Python

To write answers to a file, compute them with `evidence=True`, as the first
run on this page did. Pass the attached answers and the versions of the
packages to `project_answers`, which adds the version of NetLab-Model and
validates the document:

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

The [answers file](answers.md) page explains how to read the document.

## Ties follow the model's order

When an equal split leaves a remainder, the extra units go to the first next
hops in the order of their model addresses. Names compare as text and counted
indices as numbers, so `hop[2]` comes before `hop[10]`. Parallel links to the
same next hop follow the order of links in the [detailed
inspection](cli.md#inspect).

To see the effect, save this model as `ties.yaml`:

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

An equal split of five units sends three through `hop[2]` and two through
`hop[10]`. The path through `hop[2]` can carry only two, so admission stops at
four:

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

If you swap the capacities of the two paths, the odd unit still goes through
`hop[2]`, which can now carry it, and all five units arrive.

## Converged Open/R

A domain with `forwarding: {routing: open_r, admission: none}` is computed as
an Open/R network after it has converged. Each router splits its traffic
equally among its next hops on shortest paths and counts parallel links as
separate next hops. Whole paths can therefore get unequal shares. If S sends
12 units to D and reaches it through A or B at the same cost, A and B get 6
units each, also when A has two parallel links to D and B has one. The links
from A to D then carry 3 units each and the link from B carries 6.

Open/R uses the larger of the metrics at the two ends of a link, so a link
with cost 1 in one direction and 9 in the other costs 9 both ways, where
`shortest_paths` would keep 1 and 9. Soft drains are applied at each end
before the larger metric is taken. Draining a destination therefore makes the
last link to it more expensive, with no further cost for its address.

## Controller placements under failures

NetGraph can send the failure cases of a computed placement to Core in one
call. The answer is the same as solving the cases separately, including
whole-unit ties, refusal reasons, link loads and delivery by path cost.
Traffic must be measured. Each demand must have one physical source and one
distinct destination. All priorities must use the same admission rule.

- With `admission: controlled`, every demand must use centralized TE with
  optimized source allocation and unrestricted routes, without a mesh,
  tunnel count or headroom pricing. Only admitted traffic consumes capacity.
  A demand can be refused for lack of a route or lack of remaining capacity.
  Controlled `max_scale` probes still use the per-case calculation.
- With `admission: none`, each priority can use controller LSP meshes or
  plain shortest-path ECMP. A demand on a mesh must use one LSP set. ECMP
  splits equally and includes parallel links. The two kinds of routing can
  occur at different priorities.

The batch handles failed nodes, excused traffic at failed ends, link failures
and exclusions. Only an all-LSP batch can also carry last-resort edge marks
or start with disabled zero-capacity links. A partial capacity reduction with
headroom pricing, a silent drop or a change to a metric between cases needs
the per-case calculation. Fixed link metrics are part of the graph.

NetGraph also solves cases separately for other admission or routing
combinations, forecasts, uncertain offers, recorded forwarding, delay bounds,
pools, explicit supports, weighted sources, policy-specific last-resort sets
or a total offer of at least 2^62 units. The batch supports totals, loads,
costs, healthy reference costs and cost distributions. Requests for plans,
edge flows by demand, forwarding programs or delay distributions use the
per-case calculation. NetGraph chooses before solving and reports any batch
error to the caller.

The question must have a single routing domain. For convergence over time, use
NetLab-Sim.

## Settled BGP

A domain with `routing: bgp` and `admission: none` is computed with the routes
on which BGP settles after each failure and in each maintenance state. Give each
router its `asn`, and inside an AS choose `igp: shortest_paths` or
`igp: open_r`. Both IGPs use an adjacency only while the link has capacity in
both directions. A `down` failure in either direction removes the adjacency.
A `drop` failure leaves it up and loses data sent in the affected direction.
No timers are needed. The rules come from
[NetLab-Sim](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#shared-bgp-rules),
so for changes Sim can run, the answer is the state in which the time question
comes to rest. Sim refuses an authored one-way link and a directional `down`.

Here two backbone planes, each an AS with a controller placement of its own,
join the sites S and T. The demand is one between the sites, and BGP divides it
over the planes:

```python
planes = build_model({
    "units": {"resolution": 1},
    "network": {
        "nodes": {"S": {"asn": 65101}, "T": {"asn": 65102},
                  "p1a": {"asn": 65001}, "p1b": {"asn": 65001},
                  "p2a": {"asn": 65002}, "p2b": {"asn": 65002}},
        "links": {
            **{f"S-p{p}": {"ends": ["S", f"p{p}a"], "capacity": 400} for p in (1, 2)},
            **{f"p{p}": {"ends": [f"p{p}a", f"p{p}b"], "capacity": 100} for p in (1, 2)},
            **{f"T-p{p}": {"ends": [f"p{p}b", "T"], "capacity": 400} for p in (1, 2)},
        },
    },
    "domains": {
        "plane-1": {"nodes": ["p1a", "p1b"], "failure": {}},
        "wan": {
            "nodes": "**",
            "forwarding": {"routing": "bgp", "igp": "open_r", "admission": "none"},
            "meshes": {"te": {"demands": "**", "routing": "centralized_te",
                              "count": 16, "admission": "none"}},
        },
    },
    "demands": {"st": {"source": "S", "destination": "T", "rate": 160}},
    "failures": {"plane": {"domains": "plane-1"}},
    "questions": {"q": {"type": "placement", "demands": "**", "failures": "plane"}},
})
request = ask(planes, "q")
answer = attach(planes, request, frontend.run(request))
(study,) = answer.studies
names = ("offered", "delivered", "lost_capacity", "excused")
for case, state in enumerate(("healthy", "plane 1 down")):
    print(state, *(study.value(name, case)[0] for name in names))
```

<!-- example: output -->

```text
healthy 160 160 0 0
plane 1 down 160 100 60 0
```

The columns give the offer, delivery, capacity loss and excused traffic in
Gb/s. With plane 1 down, BGP sends all 160 into plane 2, which carries 100.
Both endpoints remain up, so the full offer counts toward the loss.

Before it settles a case, NetGraph checks that it can come to rest in one state
only. It can come to several if the losses of one AS change what the LSPs of
another have to carry, and back, as with two demands of one priority that cross
two ASes in opposite order. The state then depends on earlier failures, also in
the healthy network. Such a case fails with a message that names the meshes and
the ASes, and so does one whose losses on full links do not settle. Several
backbone planes come to such a case only through a site that carries traffic from
one plane to another, which `ebgp_export: own` on the sites rules out. If an AS
has several parts that only other ASes join, the message also names a router of
the part. The other cases have their results, but a question whose limit needs
the failed case has no verdict.

The check asks whether a full link can lose traffic on such a way, whatever was
laid before. For each direction it adds up what all LSPs that can come to use it
may carry. An LSP takes a path of more metric only if each cheaper path has a
direction that can be full by this count. So two regions with rings and demands
both ways have an answer as long as the LSPs of least metric fit. Each of several
parallel links is counted as if all LSPs over them were on that one, because the
LSPs of an earlier laying and of the present one can meet there. A case can thus
be left open although only one state is at rest. Such a network need not come to
it: if one head programs its table later than another, the controllers can change
between two layings for ever.

A case also fails if the routers of one AS send traffic round in a loop, which
they can do if their `allowas_in` differs. The message names these routers. A
time question gives the loss.

`frontend.refused_routes(model)` finds routers that lack a route to a demand's
destination because they rejected announcements whose AS paths contain their own
AS number more times than `allowas_in` permits. It checks questions that
`netlab_model.ask` can bind without other answers, so it skips placements that
depend on a `max_scale` answer. For a static question it checks each maintenance
state with no failures. For a time question it checks the network without
maintenance, then each task individually in each of its distinct drain states.
It returns one representative `RefusedRoute` for each AS number and limit.
NetLab displays these as warnings.

`cost`, `min_cut` and `plan` are marked
`inapplicable`, and `forwarding`, `delay_distribution` and `cost_distribution`
are refused. NetLab-Model's [settled
BGP](https://github.com/networmix/NetLab-Model/blob/v0.5.0/docs/language.md#settled-bgp)
says which questions it refuses, how the units of a demand are dealt out and
what a new name can change.

## Retain loads of selected cases

For [eligible placements](#controller-placements-under-failures), NetGraph
asks Core for at most eight workers, subject to the case count and the
solver's worker budget. For controlled TE, Core can use fewer workers to
limit memory for simultaneous flows. It processes cases in windows of up
to four times the worker count. Memory for the answers grows with the
number of distinct readings and the loads retained.

For a computed placement, pass `load_selection=frontend.LoadSelection(required,
groups, candidates)` to `frontend.run`. A three-tuple works too. Each column
contains one entry per case, in study order and then case order. Group numbers
are integers from 0 to 2⁶³ − 1. The two masks accept booleans and integers 0
and 1. For three cases, `LoadSelection([1, 0, 0], [0, 0, 0], [0, 1, 1])`
retains a successful control and compares the two failures. Both are kept if
they tie for a positive loss. Only successful cases supply loads. Each group
compares the loss in units after excusing failed endpoints, even when it spans
several studies.

The returned `frontend.SelectedResult` has one mapping in `selected_loads`
per study. A key is the zero-based case number in that study. Its value is
a read-only int64 array of units, in the order of `request.scope_keys`, then
`request.network.link_rows`, then the sending end A or B. A retained case
with no traffic has an array of zeros. The usual `outputs.loads=True` keeps
all loads. Outside the Core batch, NetGraph computes loads for every
case and selects readings as each batch of results becomes available. A
large batch can need memory for many more cases than the final selection.
