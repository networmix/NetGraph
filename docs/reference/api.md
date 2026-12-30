# Python API

This page explains, by topic, what NetGraph computes for each type of question
and how to read the results in Python. The [examples](questions.md) show
complete programs, and the [generated reference](api-full.md) lists every
public name.

## NetLab-Model questions

NetLab-Model's `ask` resolves a question,
[`frontend.run`](api-full.md#ngraphfrontendrun) computes it, and `attach`
gives the results under the addresses of the model. This is the placement of
[the tutorial's `model.yaml`](../getting-started/tutorial.md):

```python
from netlab_model import ask, attach, read_model
from ngraph import Outputs, frontend

model = read_model("model.yaml")
request = ask(model, "ecmp")
result = frontend.run(request, outputs=Outputs(reference_cost=True))
answer = attach(model, request, result)
study = answer.studies[0]
print(study.value("delivered", 0))
print(answer.native.reference_cost)
```

<!-- example: output -->

```text
[4]
(1,)
```

`study.value` returns one rate for each demand, here 4 Gb/s for the only one.
The tuple is the [reference cost](#healthy-reference-path-cost) of the single
flow. A demand can expand into several flows, which are called its *leaves*.
`study.leaves` identifies them, and `study.leaf_value("delivered", 0)` gives
their rates.

`frontend.run` takes these keyword arguments:

| Keyword | Default | Use |
| --- | --- | --- |
| `workers` | `None` | Maximum threads for cases. `None` sets the limit to the CPU count. NetGraph may use fewer, including one for repeated short native calls per demand. |
| [`outputs`](api-full.md#ngraphoutputs) | `Outputs()` | Extra readings, for example `Outputs(edge_flows=True)`. |
| `evidence` | `False` | `True` keeps the data needed to [publish the answers](questions.md#publish-from-python). |
| [`load_selection`](questions.md#retain-loads-of-selected-cases) | `None` | Keep link loads for chosen cases and for cases tied at the largest positive loss in each group. |

Two exceptions report bad input. [`InputError`](api-full.md#ngraphinputerror)
concerns an argument and has a `path`, a `reason` and a `value`. For example,
`workers=0` fails at the path `("workers",)`. `netlab_model.Refused` concerns
the model, and its `refusals` have messages and places in the model. Forwarding
refusals use the model's field names and values. Case-specific errors during
placement and replay name the question, study and case, with alternative
combinations of failure causes where applicable. This includes placements
computed individually for `Outputs(plan=True)`. An error in a separate healthy
run identifies it as the healthy reference.
For example, requesting `loads` of a `max_flow` question raises `Refused`.
With `evidence=True`, requesting those loads raises
`InputError` at the path `("outputs", "loads")`. Use `edge_flows` for the flow
of each pair. The `calls` and `cost` readings of a maximum flow require
`evidence=True`.

## Tunnels for a controller

[`frontend.place_tunnels`](api-full.md#ngraphfrontendplace_tunnels) computes
the paths of a centralized controller for a simulator. NetLab-Sim asks for
them when the controller first reads the network, and again when a later
reading finds another topology or other offers. The arguments are a time
question whose demands use meshes, the topology that the controller sees, with
one `TopologyEdge` for each direction, and the traffic that each head offers,
as `TunnelOffer` values. The metrics, capacities and loads come from this
topology and not from the model.

The result groups the LSPs of each offer by path. Each NetLab-Model `Tunnel`
names the mesh, head, tail and links, and lists the LSP numbers in `lsps`.
Meshes are placed in priority order. Earlier meshes take their planned
bandwidth, and earlier traffic outside the meshes takes the measured load
reported by the topology.

## Capacity

`max_flow` finds the maximum flow of each pair of endpoints as if the pair had
the network to itself. Several pairs can count on the same capacity, so the
sum of their maxima can be more than the network carries at once. For demands
that compete, use a placement.

`study.value("flow", case)` gives the rate of each pair. The exclusions of the
question apply in every case, also in the healthy one, as in this
[example](questions.md#keep-traffic-off-selected-elements).

## Failure cases

Failures, maintenance and studies are set on the question. `answer.studies`
has the studies in model order, and each study numbers its cases from zero. A
case that could not be computed has no measurements, so check
`study.failure(case)` before you take a missing number for zero. A failure
with the effect `drop` tests the forwarding that was installed before the
failure. A capacity reduction is applied before [rounding](../concepts.md).

Two optional readings describe what limits a flow, and they answer different
questions. For `saturated_boundary_edges`, start at the sources of a row and
follow every direction that still has spare capacity after the row was placed.
The boundary is made up of the usable directions of positive capacity that
lead out of the part reached. A [minimum
cut](https://github.com/networmix/NetGraph-Core/blob/v0.16.0/docs/semantics.md#the-result)
uses the residual network of a maximum flow instead, where flow can also be
undone, and it can include directions of zero capacity.

### Routing-domain transit

A router outside all routing domains may carry transit traffic. A router in
one or more domains may do so if one of them permits transit, or if one of
them contains a physical endpoint of the flow. Each leaf counts with its own
endpoints, even if its sources form a pool with a virtual ingress. A set of
label-switched paths (LSPs) that several flows share may use only the routers
that are open to all of them.

### Per-demand exclusions

`exclude` on a demand or a demand set keeps that traffic off nodes, links or
sending directions in placements and scale searches, while other demands can
still use them. If no permitted path is left, a computed placement counts the
loss in `lost_path_units`. For `max_flow`, the `exclude` of the question
applies to every pair in every case.

A demand cannot exclude its own endpoints, including the members of a pool. An
excluded element stays excluded even if a last-resort preference would allow
it. An explicit route or a set of allowed edges that crosses an exclusion is
refused where it is written, and forwarding that a WCMP controller computes
does not support exclusions per demand.

## Placement and installed forwarding

Demands with a lower priority number are placed first. Each priority uses the
capacity and the reservable bandwidth that earlier traffic and reservations
leave. All demands of one priority must have the same admission mode:

- **`admission: controlled`** grants whole units in turns, so that demands
  share a full link fairly. The next unit goes to the unfinished demand with
  the smallest `(2x + 1)/(2a)`, where `x` is what it has been granted and `a`
  what it offers. Ties follow the address of the demand and the order of its
  branches. For example, two offers of 10 on a link of capacity 9 get 5 and 4.
  Between rounds the controller releases capacity that was not used and tries
  again for demands that fell short. See [Placing one controlled
  priority](https://github.com/networmix/NetGraph-Core/blob/v0.16.0/docs/semantics.md#placing-one-controlled-priority).
- **`admission: none`** sends the full offers. On a congested direction the
  demands share the capacity by [highest
  averages](https://github.com/networmix/NetGraph-Core/blob/v0.16.0/docs/semantics.md#losses-on-shared-edges):
  the next unit goes to the one with the largest
  `arriving_units / (granted_units + 1)`. If this calculation runs in a cycle
  or reaches its iteration limit, the case has a forwarding failure and no
  measured loss.

### Paths laid for a forecast

Forwarding with `routing: centralized_te`, with or without a mesh, has the
fields `traffic_matrix` and `headroom`. With `traffic_matrix: measured`, the
default, the paths are computed for the offers of each case. With `forecast`
they are computed once for each failure state, for the declared rates times
`headroom`, and every case sends its own offers over them. The [example with
uncertain demand](questions.md#draw-uncertain-demand) uses this.

The forecast is placed with controlled admission in priority order, whatever the
written `admission`, and the units placed on each path become its share of the
traffic. The LSPs of a mesh have equal shares, and [its demands share
them](https://github.com/networmix/NetLab-Model/blob/v0.5.0/docs/language.md#how-demands-share-the-lsps)
as they do without a forecast. If the forecast does not fit, the paths that were
placed stay. A demand that got no path has no tunnel, and its traffic counts as
capacity loss. LSPs for a forecast are laid before others of the same priority,
which get the capacity that is left.

The written `admission` then applies to the actual offers. With `controlled`,
the shares stay fixed and a demand stops growing when one of its paths is
full. With `none`, everything is sent and the excess is lost on the congested
links. `none` does not need a tunnel count here, because the paths exist
before the traffic arrives.

A mesh demand that one flow splits between several tails is refused with
`forecast`. Write a demand for each tail instead. `max_scale` and `max_flow`
questions ignore the two fields: a scale search computes the paths for each
demand that it tries.

In a network with thousands of paths, a controlled case in which links fill up
takes much longer to compute than one that fits.

### Replay

A replay sends traffic through forwarding that already exists. With
`forwarding: {from: question}` it takes the forwarding that another placement
installed and applies new failures or drains to it. Traffic that cannot reach
its destination because a route is cut counts as path loss, and traffic turned
away for lack of capacity counts as capacity loss.

Two device settings decide what the head of a tunnel does when an LSP fails:

| The LSP fails | Setting | On | Off |
| --- | --- | --- | --- |
| on the head's own link | `local_repair` | the head splits its traffic over the other LSPs, including any that failed further along | the traffic is lost on the link |
| further along | `switchover` | the head splits its traffic over the live LSPs, and drops it if none is left | the traffic is lost at the break |

For example, a head with `local_repair: true` and `switchover: false` sends 40
over two LSPs. If the first link of one of them fails, all 40 arrive. If its
second link fails, 20 arrive. If all LSPs of a head leave over a failed link,
the traffic is lost on those links whatever the settings. When the result
depends on a setting that the model does not state, NetGraph refuses the
question.

With `forwarding: {table: saved}` the forwarding comes from a [recorded
table](questions.md#replay-a-recorded-table). If the table includes offers,
the replay uses those amounts. Otherwise it takes the offers from the
question's demands and applies the admission rules on the captured network
before replaying them in the target cases. You can read loads and flows by
direction. Residual capacities, flows by source, the forwarding program and
costs are unavailable for this replay.

For each case of a `placement` question, `ResultStudy.fullest` has the direction
with the greatest carried load divided by capacity, without any extra output and
also in the replay of a table. Both are in units of `q`, and the capacity is
rounded down after circuit losses. Directions without capacity in the case do not
count. Ties follow the addresses of the link, the sending node and the receiving
node, also when no direction carries traffic, and `ties` counts the other directions
with the same share. A case that failed, or without any direction with capacity, has
`None`. A `max_utilization` limit is checked against
this direction.

To keep the forwarding that a placement computed, use
`Outputs(forwarding=True)` without `evidence=True`. In each `Forwarding`,
`rows` identifies the leaves and `programs` describes their forwarding in the
source case. Each tunnel has an `entry_id`, and a tunnel that its cost limit
rejected has the status `bound_exceeded`.

### Path cost

`Outputs(cost_distribution=True)` groups the delivered units by the cost of
the path they took. Only physical links count, without the virtual connections
of a pool and without preferences on the prefix of a destination. Paths of
equal cost share a bin, and a flow that delivers nothing has an empty
histogram. NetGraph refuses the histogram of a placement if it cannot tell
which path a unit took, for example when a router splits over paths of
different cost, with the weights of a WCMP controller, or in a replay. A
`max_flow` question can give the marginal cost of a growing flow instead.

### Healthy reference path cost

`Outputs(reference_cost=True)` adds `answer.native.reference_cost`, a tuple in
the order of `answer.native.rows`. Each entry is the smallest total metric
between the endpoints of the leaf in the network without traffic, failures or
drains, over directions with positive capacity and subject to the transit
rules and exclusions. Attachments of a pool cost nothing. A leaf without a
path has `None`.

The tuple exists only in Python and is not published, even with
`evidence=True`. Recorded tables, `max_flow` and `max_scale` refuse the option
at `("outputs", "reference_cost")`.

### Path delay

A `max_delay` limit on a placement counts the units that arrive within a
one-way delay. `study.delay_within(case)` gives the counts in the order of the
demand groups. The required share refers to the offered traffic without the
traffic that is excused because its own endpoint failed. Each reading's
`within` is an integer for an exact count or a pair `(lower, upper)` when
both proven bounds give the same verdict. A group meets the limit if the
lower count meets the required share. It violates the limit if the upper
count falls short. If the bounds straddle the threshold in a case that
contributes to the verdict, `attach` raises `netlab_model.BoundRefused`.

For the full histogram, request `Outputs(delay_distribution=True)` and read
`study.output("delay_distribution", case)`. Every forwarding direction then
needs a delay, and an error names the direction that has none. NetGraph
refuses the histogram if it cannot assign the delivered units to path delays.
The limit alone may still be computable in that case.

## Maximum scale

`max_scale` multiplies the demands by the multiples of the question's
`resolution`, a step for the factor that has nothing to do with the bandwidth
unit, and finds the largest factor at which they still fit. An optional
`up_to`, a whole multiple of the step, limits the search. So does the numeric
range of the engine. With fixed routes and forwarding splits, the search
can bisect the grid because the full-offer load on each direction cannot
decrease as the factor grows. For equal-share ECMP between single endpoints
without admission, NetGraph can estimate the limit from full loads. It uses
ordinary placements to confirm the largest fit and the next refusal, or just
the fit at `up_to`. If the estimate misses, the original search continues.
With load-dependent route selection, a smaller
factor can fail where a larger one fits. The
[search history](answers.md#check-a-scale-result) shows the factors actually
tried by placement, including the step above the largest fit unless it reached `up_to`.

`answer.scalar` is the smallest result of the cases that count: case 0 of each
study and every case with a positive probability or a positive number of
draws. A case in which every factor fits does not limit the answer. If no
factor fits in one of the cases that count, `attach` returns an answer with
`answer.scalar` set to `None`. Read the case's `scale` and `stop_reason` in the
[search results](answers.md#check-a-scale-result) and check its `causes` for the
failed elements. If the first step exceeds the surviving capacity, a finer
step may find a smaller factor. A cut that disconnects a live source from its
destination needs a surviving route to carry any positive demand.

`attach` raises `netlab_model.Refused` and asks for `up_to` if every case that
counts is unlimited. If the forwarding calculation fails during a search
that counts, or if the search of
one such case needs more than 1,024 trials, it is `netlab_model.BoundRefused`.
In the latter case, reduce `up_to` or choose a larger step.

A [dependent placement](questions.md#use-a-scale-answer-in-placement) uses the
factor and the quantum of the answer. The factor is known to fit only for the
demands and cases of the search.

If a router has weight 0 for all of its next hops, the result can depend on
the quantum: a branch that leads to this router can get zero units at a coarse
quantum and some at a finer one. Use `units.resolution: auto` to check the
result at the automatic quantum.

## Network values

The attached studies use model addresses and rates. `answer.native` gives the
arrays of the engine instead, which use indices of nodes and links and whole
units of `q`. In them a [`DirectedLink`](api-full.md#ngraphdirectedlink)
stands for a link and the node that sends.

| Question | `answer.native` |
| --- | --- |
| Computed placement | [`PlacementAnalysis`](api-full.md#ngraphplacementanalysis) of the healthy network |
| Maximum scale | One [`MaxScaleAnalysis`](api-full.md#ngraphmaxscaleanalysis) for each case, in study order |
| Maximum flow or recorded table | `None` |
