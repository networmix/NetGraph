# Python API

## NetLab-Model questions

Use `ask` to resolve a model question, [`frontend.run`](api-full.md#ngraphfrontendrun)
to compute it and `attach` to read results by model address.
For [the tutorial's `model.yaml`](../getting-started/tutorial.md), the first
case has one demand and delivers 4 Gb/s.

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

The list gives delivered rates by demand. The tuple gives a
[reference cost](#healthy-reference-path-cost) of 1 for the single flow.
A demand can expand into several flows, called *leaves*. Use
`study.leaves` to identify them and `study.leaf_value("delivered", 0)`
for their individual rates.

| Keyword on `frontend.run` | Default | Use |
| --- | --- | --- |
| `workers` | `None` | Use the CPU count for parallel cases, or supply a positive integer to limit threads. |
| [`outputs`](api-full.md#ngraphoutputs) | `Outputs()` | Request extra readings such as `edge_flows=True`. |
| `evidence` | `False` | Set to `True` to [publish answers](questions.md#publish-from-python). |

For an [`InputError`](api-full.md#ngraphinputerror), check `path`,
`reason` and `value`. For example, `workers=0` fails at `("workers",)`.
For `netlab_model.Refused`, inspect `error.refusals` for messages and
model locations. A reading can depend on both the question and the
publication mode. For `max_flow`, requesting `loads` raises `Refused`
without evidence and `InputError` with evidence. Use `edge_flows`
to read each pair separately.

## Tunnels for a controller

[`frontend.place_tunnels`](api-full.md#ngraphfrontendplace_tunnels) is the
path computation of a centralized controller. A simulator calls it each time
the controller reads the network. It takes a time question whose demands use
meshes, the topology the controller sees (`TopologyEdge` per direction) and the
traffic each head offers (`TunnelOffer`). It returns one `Tunnel` per strict
path with its weight.

The answer is that of a placement on the same topology. Meshes are placed in
priority order, and later ones use the capacity the earlier ones leave. The
metrics and capacities come from the given topology and not from the model.

## Capacity left in a case

[`frontend.available_capacities`](api-full.md#ngraphfrontendavailable_capacities)
gives what a case leaves of each direction's capacity. Divide a load by it to get
the share that `max_utilization` bounds. With `resolution: 1`, a link of 41 Gb/s
over two circuits has 20 Gb/s left when one of them fails, so a load of 20 Gb/s
fills it. The call reads only the model, the failed elements and the quantum, so
it also serves an answer that was saved earlier.

## Capacity

`max_flow` finds the maximum flow of each endpoint pair independently.
Pairs can use the same capacity, so adding their maxima can overstate
what the network can carry at once. For competing demands use placement.

Read pair rates with `study.value("flow", case)`. The native reference keeps
the question's exclusions but omits study failures and maintenance drains.
The [exclusion example](questions.md#keep-traffic-off-selected-elements)
shows a failed case with zero delivery and a healthy reference of 10.

## Failure cases

Set failures, maintenance and studies on the question. Iterate over
`answer.studies` in model order. Case numbers start at zero within each
study. Check `study.failure(case)` before interpreting a missing measurement
as zero. A `drop` failure tests forwarding installed before the drop.
A capacity reduction applies before [rounding](../concepts.md).

To read `saturated_boundary_edges`, start at the row's sources and follow
directions with spare capacity. The boundary consists of eligible,
positive-capacity directions leaving the reachable set. It uses the row's
snapshot in the delivery case. A [minimum cut](https://github.com/networmix/NetGraph-Core/blob/v0.15.0/docs/semantics.md#the-result)
instead uses the residual network of a maximum flow, including the option
to undo flow. Its boundary can include directions with zero capacity.

### Routing-domain transit

A router outside all routing domains may carry transit traffic. A router
in one or more domains may do so if any of them permits transit or contains
a physical endpoint of the flow. Each leaf uses its own endpoints, even
when a virtual ingress connects a pool of sources. A shared set of
label-switched paths (LSPs) may use only routers open to every flow
that shares it.

### Per-demand exclusions

`exclude` on a demand or demand set removes nodes, links or sending
directions for that traffic in placement and maximum scale. Other demands
can still use them. If exclusions leave a demand with no permitted path,
computed placement records the resulting loss in `lost_path_units`.
On `max_flow`, the question's exclusion applies to every pair, including
the healthy reference.

A last-resort preference cannot reopen an excluded element. A demand
cannot exclude its own endpoints, including pool members. Computed WCMP
controller forwarding refuses per-demand exclusions. An explicit route
or set of allowed edges that crosses an exclusion is refused at that input.

## Placement and installed forwarding

Lower priority numbers go first. Each priority uses the service capacity
and reservable bandwidth left by earlier traffic and reservations.
Demands at the same priority must use the same admission mode.

- **Controlled admission** grants whole units in turns. Among unfinished
  requests, the smallest `(2x + 1)/(2a)` goes first, where `x` is the current
  grant and `a` the offer. Ties follow demand address and branch order.
  Two offers of 10 on a link of capacity 9 get 5 and 4. The controller
  releases unused capacity between rounds and retries short requests.
  See [Placing one controlled priority](https://github.com/networmix/NetGraph-Core/blob/v0.15.0/docs/semantics.md#placing-one-controlled-priority).
- With **`admission: none`**, forwarding sends the full offers. A congested
  direction shares its capacity by [highest averages](https://github.com/networmix/NetGraph-Core/blob/v0.15.0/docs/semantics.md#losses-on-shared-edges).
  The next unit goes to the demand with the largest
  `arriving_units / (granted_units + 1)`. If sharing cycles or reaches the iteration
  limit, the case has a forwarding failure and no loss measurement.

### Paths laid for a forecast

`ForwardingModel` and `Mesh` with centralized TE have `traffic_matrix` and
`headroom`. With `measured`, the default, the paths are computed for the offers
of each case. With `forecast` they are computed once for each failure state, for
the declared rates times `headroom`, and each case sends its own offers over
them.

- The paths are laid by controlled admission in priority order, whatever
  `admission` says. The units placed on each path become its share.
- If the forecast does not fit, the paths that were placed stay. A demand
  that got none has no tunnel, and its traffic counts as capacity loss.
- The written `admission` then applies to the offers. `controlled` keeps
  the shares, so a demand stops growing when one of its paths is full. `none`
  sends everything and loses the excess on the congested links.
- `none` is also allowed without a tunnel count, because the paths exist before
  the traffic arrives.
- A mesh demand split between several tails by one flow is refused.
  Ask for the tails as separate demands.

The time of a case depends on whether it fits. In a network with thousands of
paths, a controlled case with full links takes far longer than one without.
Python API callers pass constant rates. NetLab-Model questions supply the
[drawn demand](questions.md#draw-uncertain-demand).

A scale search computes the paths for each demand it tries, so `max_scale` and
`max_flow` questions do not read these fields.

### Replay

`forwarding: {from: question}` uses an earlier installation under new
failures or drains. Traffic that cannot reach its destination after a route is cut counts
as path loss.
Traffic turned away at admission for lack of capacity counts as capacity
loss. Device settings can enable local repair or LSP switchover. If the
outcome depends on a missing setting, NetGraph refuses the question.

The two settings divide the failures of a tunnel head between them:

| The LSP fails | Setting | On | Off |
| --- | --- | --- | --- |
| on the head's own link | `local_repair` | the head splits its traffic over the other LSPs, including any that failed further along | the traffic is lost on the link |
| further along | `switchover` | the head splits its traffic over the live LSPs, and drops it if none is left | the traffic is lost at the break |

A head sends 40 over two LSPs with `local_repair: true` and `switchover: false`.
If the first link of one LSP fails, all 40 arrive. If its second link fails,
20 arrive. If every LSP of a head leaves over a failed link, the traffic is lost
on those links whatever the settings.

Use `forwarding: {table: saved}` to [replay a recorded table](questions.md#replay-a-recorded-table).
The target uses the capture's injections. You can read loads and directional
flows. The original solver's residuals, per-source flows, forwarding
program and cost readings are unavailable.

With `max_utilization`, replay ranks all directions with positive capacity
in the target case by carried load divided by capacity. Both are in units
of q, with capacity rounded down after circuit reductions. Ties follow
typed addresses in link, sending-node and receiving-node order, even when
every direction carries zero. `ResultStudy.fullest` keeps the witness with the
default outputs. Its entry is `None` if no direction has positive capacity.

To keep a computed installation in Python, use `Outputs(forwarding=True)`
without publication evidence. Its `rows` identify the leaves or pairs and
`programs` describe their forwarding in the source case. Each tunnel has
an `entry_id`. A tunnel rejected by its cost limit reports `bound_exceeded`.

### Path cost

`Outputs(cost_distribution=True)` groups delivered units by actual path
cost. Physical cost excludes virtual pool connections and destination
prefix preferences. Equal costs share a bin, and zero delivery gives an
empty histogram. NetGraph refuses a placement histogram if it cannot
assign delivered traffic to costs, for example on a mixed-cost split,
a WCMP controller table or replay. A capacity question can instead report
the marginal cost of increasing flow.

### Healthy reference path cost

`Outputs(reference_cost=True)` adds `answer.native.reference_cost` in
`answer.native.rows` order. Each entry is the least total physical metric
between the leaf's endpoints before any traffic, failures or drains.
Directions need positive capacity. Transit rules and exclusions apply.
Pool attachments add no cost. A leaf without an eligible path gets `None`.

This tuple stays in Python even with `evidence=True`. Recorded tables,
`max_flow` and `max_scale` refuse the option at `("outputs", "reference_cost")`.

### Path delay

Set `max_delay` on a placement to count units delivered within a one-way
delay limit. Read `study.delay_within(case)` in demand-group order.
The required share uses offered traffic after removing traffic excused
because its own endpoint failed.
If the count cannot be determined for a case that contributes to the
verdict, `attach` raises `netlab_model.BoundRefused`.

Request `Outputs(delay_distribution=True)` for the full histogram and read
`study.output("delay_distribution", case)`. Supply a delay for each
forwarding direction in the model's time unit. A missing delay names the
direction. If the forwarding data cannot attribute delivered units to
path delays, NetGraph refuses the histogram request even when it can
check the bound alone.

## Maximum scale

`max_scale` tests positive multiples of the question's `resolution`, a
step in scale factors separate from the network's bandwidth unit.
An optional `up_to` must be a whole multiple of the step. The search
finds the largest fitting grid point within the limit and the engine's
offer range for each bounded case. A smaller factor can fail
even when a larger one fits. The [search record](answers.md#check-a-scale-result)
shows which factors were tested and why the search stopped.

`answer.scalar` is the least finite maximum over the cases that count.
These include case zero in each study and cases with positive probability
or a positive draw count. A case where every multiple fits imposes no
limit. If no positive factor fits in a counted case,
`answer.scalar` is `None`.

If every counted case is unbounded, `attach` raises `netlab_model.Refused`
and asks for `up_to`.
If forwarding fails during a counted search or the probe budget runs out,
`attach` raises `netlab_model.BoundRefused`. For a budget refusal, reduce
`up_to` or increase the grid step. A [dependent placement](questions.md#use-a-scale-answer-in-placement)
reuses the factor and quantum. Changing the demands or cases can change
what fits.

With an all-zero next-hop row, the maximum scale can depend on the
bandwidth quantum. A branch leading to that row can receive zero units
with a coarse quantum and a positive share with finer units. Use
`units.resolution: auto` to check the scale at the automatic quantum.

## Network values

Use the attached studies for model addresses and rates. Native arrays use
node and link indices and whole units of `q`. A
[`DirectedLink`](api-full.md#ngraphdirectedlink) identifies a link and
the sending node. `answer.native` depends on the question.

| Question | Native result |
| --- | --- |
| Computed placement | Healthy [`PlacementAnalysis`](api-full.md#ngraphplacementanalysis) |
| Maximum flow | Healthy [`CapacityAnalysis`](api-full.md#ngraphcapacityanalysis) |
| Maximum scale | One [`MaxScaleAnalysis`](api-full.md#ngraphmaxscaleanalysis) per case in study order |
| Recorded table | `None` |
