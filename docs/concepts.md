# How NetGraph computes

Each link has two directions. A question can use different capacities and
metrics in each direction. A *study* groups cases for a plan state. Each
*case* describes which elements fail or lose capacity. The cases share the
same bandwidth unit, so their counts are comparable.

## Precision and the choice of q

NetGraph moves whole units of traffic. One unit, the *quantum* `q`, is a
rate in the model's units (Gb/s by default). Multiply a result in units by
`q` to get the rate. For example, 8 units at `q = 0.5` mean 4 Gb/s.

### What gets rounded?

| Quantity | At `q = 1` | Rule |
| --- | --- | --- |
| Available capacity of 2.5 | 2 units | Round down after any circuit losses. |
| Demand of 2.5 | 3 units | Apply the scale exactly, then round up once, before splitting the demand. |
| Tunnel design amount or minimum unreserved bandwidth of 2.5 | 3 units | Round up. |

Each conversion changes the amount by less than one quantum. Splits and
routing decisions can change delivery by more. For example, a rounded
request may no longer fit on a path.

A zero capacity is valid. A positive forwarding capacity below one quantum
causes a refusal, even if it falls below `q` only after a failure or during
table replay. At `q = 1`, a direction with 0.9 Gb/s cannot carry one unit.
At `q = 0.5`, it can carry one.

### Choose a resolution

Set `units.resolution` to a power of two from 2⁻³² through 2³² to fix `q`.
The default, `auto`, chooses it once per question. It uses the network and
question inputs before failures. A placement that reads a
[scale answer](reference/questions.md#use-a-scale-answer-in-placement)
inherits that answer's quantum.

With `auto`, the target `p` is `units.precision`, default `0.001`, with
`0 < p ≤ 0.5`. NetGraph chooses the largest supported power of two at or
below both of these bounds, ignoring a bound with no positive input.

- The input bound is `p` times the smallest positive bandwidth input.
- The split bound is `p` times the smallest positive directional capacity
  divided by a count that accounts for the network size, equal splits and
  tunnels.

If both bounds are absent, selection starts at 2³². If a bound falls below
2⁻³², it starts at 2⁻³². Each amount and the sum of directed capacities,
including added pool connections, must fit in fewer than 2⁶² units.
Automatic selection doubles `q` as needed to fit this range and refuses
the question if no supported value works. A fixed resolution cannot change
to accommodate an overflow.

For the [tutorial](getting-started/tutorial.md), changing `resolution: 1` to
`resolution: auto` gives a split count of 7/2 and a split bound of
`0.001 × 2 ÷ (7/2) = 1/1750`. The chosen `q` is 1/2048. The placement
delivers 8192 units, still 4 Gb/s. See the [units report](reference/answers.md#units-report)
to check which bound determined your result.

If a failure leaves less than one unit, try a finer resolution or a smaller
`precision` with `auto`. A finer resolution is possible only within the
supported range.

## Exact amounts and costs

NetLab-Model interprets a floating-point model input by its shortest
round-tripping decimal representation. For example, `max_stretch: 1.2`
sets an inclusive cost ratio of 6/5. If the shortest path costs 5, a path
costing 6 qualifies.

When constructing native Python records directly, use an integer or
`Fraction` for `DistributedTE.max_stretch`. For bandwidth fields, a Python
float denotes its stored binary value. Integers and fractions retain their
exact values, and NumPy floating scalars retain their own precision.

## Weight tables

`edge_weights` names a table of directed links and integer weights in the
forwarding's `weights`. A router that the table does not list splits equally
over its next hops. A router that it lists needs a weight for every next hop
to which it sends traffic of the question; 0 sends nothing. A missing weight
raises `InputError` with the router, the link and the first case, in caller
order, in which the link is a next hop. All cases are checked before any is
solved. A model question reports the same refusal with the failed elements.

Routing decides what a next hop is: metrics, drains, `multipath`,
`parallel_edges` and `tie_break`, not the offer. When one link is picked by
capacity or load, that is, with a `tie_break` other than `fewer_hops`, every
link it can be picked from needs a weight. For a pinned support, the next hops
are its edges on a way from the head to a destination, in every case.

Weights affect only the split at the router where they are written. If all
its next-hop weights are zero, traffic reaching it is lost with
`admission="none"`. With controlled admission, the offer fits only up to the
last amount whose split delivers every unit. Without `edge_weights`,
`allocation="weighted"` uses the capacities. Controlled placement counts the
offer beyond the fixed routes' zero-weight limit as path loss. A separate
capacity limit can reduce the amount delivered below that path limit.
If the WCMP controller assigns zero weight to every next hop at a router
when allocating whole units, traffic blocked there counts as path loss
(`lost_path`) because the router has no forwarding row for that destination.

## Weight approximation

The weighted equal-cost multipath (WCMP) controller reduces exact shares to
integer weights. With `all_routers`, a demand's nominal rate is divided among
its sources that can reach the destination. If a reduced weight reaches
2⁶², the controller apportions a total of 2⁶² − 1 instead. The units report
records the largest relative error in the affected shares.
