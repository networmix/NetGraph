# How NetGraph computes

A question is solved for one or more *cases*. Case 0 is the network without
the question's failures, and each other case describes what has failed or lost
capacity. Cases are grouped into *studies*: every failure set that the
question names has its own study, and if the question covers several states of
a maintenance plan, it has one for each state. Every link has two directions,
which can differ in capacity and metric.

## Precision and the choice of q

NetGraph moves traffic in whole units, so that sums and comparisons are exact.
The size of one unit is the *quantum* `q`, a rate in the model's units (Gb/s
by default). A result in units times `q` is a rate: 8 units at `q = 0.5` are 4
Gb/s. All cases of a question use the same quantum, which makes their counts
comparable.

### What gets rounded?

Available capacity is rounded down, and any amount that has to fit into it is
rounded up. A result therefore never relies on capacity that is not there.

| Quantity | 2.5 at `q = 1` | Rule |
| --- | --- | --- |
| Available capacity | 2 units | Rounded down, after any circuit losses. |
| Demand | 3 units | Scaled exactly, then rounded up once, before it is split. |
| Tunnel design amount, minimum unreserved bandwidth | 3 units | Rounded up. |

Each rounding changes an amount by less than one quantum. Its effect on
delivery can be larger, for example when a demand that was rounded up no
longer fits on a path.

A capacity of zero is valid, but NetGraph refuses a question in which a
positive capacity is smaller than one quantum, because rounding would turn a
working link into a dead one. At `q = 1` it refuses a link of 0.9 Gb/s, and at
`q = 0.5` the same link carries one unit. The refusal also applies to a
capacity that becomes this small in one of the cases, after a circuit loss.

### Choose a resolution

The default, `units.resolution: auto`, lets NetGraph choose `q`. To fix it,
set `resolution` to a power of two from 2⁻³² to 2³². A placement that reads
its scale from a [`max_scale`
answer](reference/questions.md#use-a-scale-answer-in-placement) uses the
quantum of that answer.

The automatic choice aims at the relative precision `p` given by
`units.precision`, which is 0.001 by default and must be above 0 and at most
0.5. NetGraph takes the largest supported power of two that is within two
bounds:

- The *input bound* is `p` times the smallest positive bandwidth in the input.
  It limits the error of rounding a single amount.
- The *split bound* is `p` times the smallest positive capacity of a link
  direction, divided by a count that grows with the size of the network, the
  number of equal splits and the number of tunnels. It limits the error that
  many splits can add up to on one link.

For the [tutorial](getting-started/tutorial.md) with `resolution: auto`, the
smallest capacity is 2 and the count is 7/2. The split bound is
`0.001 × 2 ÷ (7/2) = 1/1750`, which is below the input bound of 1/500, so `q`
is 1/2048. The placement then delivers 8192 units, the same 4 Gb/s as with
`resolution: 1`. The [units report](reference/answers.md#units-report) of an
answer shows both bounds and which of them decided.

The choice uses the network before failures. If a failure leaves a link with
less than one quantum, `auto` does not adapt to it: lower `precision` or write
a finer `resolution`.

Every amount must stay below 2⁶² units, and so must the sum of the capacities
of all link directions. In a mesh with `source_allocation: optimized`, the
sources of a flow form a pool if it still has several of them after the demand
has been split, as with `mode: combine`. NetGraph adds a link from the pool to
each source and counts these links in the sum too, so a pool can require a
coarser quantum than the network alone. If the chosen quantum is too fine,
`auto` doubles it until everything fits, and refuses the question if even 2³²
is too small. A quantum that you fixed is never changed, so the question is
refused at once. In the two extreme cases, `auto` starts from 2³² if the input
has no positive bandwidth, and from 2⁻³² if a bound is smaller than that.

## Exact amounts and costs

A decimal number in a model means what is written, not its nearest binary
fraction. With `max_stretch: 1.2` the limit on path cost is exactly 6/5 of the
shortest path, so if the shortest path costs 5, a path that costs 6 is still
allowed.

## Weight tables

With `allocation: weighted`, a router splits traffic over its next hops in
proportion to the capacities of the links, or to the weights of a table that
`edge_weights` names. The table belongs to the forwarding's `weights` and
gives integer weights to directed links.

A weight affects only the split at the router where it is written, and a
router that is not in the table splits equally. A router that is in the table
needs a weight for every next hop that the question's traffic can take there,
in every case. A weight of 0 sends nothing over the link. If a weight is
missing, NetGraph refuses the question before solving any case and names the
router, the link and what had failed in the first case that needs it.

The next hops follow from the metrics, the drains and the options `multipath`,
`parallel_edges` and `tie_break`, and do not depend on the offered traffic. A
`tie_break` other than `fewer_hops` picks a link by capacity or load, so every
link that it could pick needs a weight. For pinned routes, the next hops are
the links of the support that lead from its head to a destination.

If all next hops of a router have weight 0, no traffic passes it. What that
means for a demand depends on `admission`:

- With `admission: none`, the traffic that reaches the router is lost there.
- With `admission: controlled`, the demand is admitted only up to the last
  amount whose split delivers every unit. The rest counts as path loss.

For example, a router S offers 8 units and splits them 3:1 over A and B, and
the next hop of B has weight 0. Without admission control, 6 units arrive
through A and the 2 units sent to B are lost. With controlled admission only
the first 3 units are admitted, because the fourth would go to B, and 5 units
are path loss. If the links could carry only 1 unit, 1 would arrive, 2 would
be capacity loss and the same 5 path loss.

## Weight approximation

The controller of weighted ECMP (`routing: wcmp_controller`) computes exact
shares and reduces them to integer weights. With `scope: all_routers`, it
divides the nominal rate of a demand equally among those of its sources that
can reach the destination.

Weights must stay below 2⁶². If a reduced weight does not, the controller
distributes a total of 2⁶² − 1 as close to the exact shares as it can, and
`weight_approximations` in the units report gives the largest relative error
of a share.

The weights of `all_routers` come from a flow in whole units, and a router
whose part of it is less than one unit can get weight 0 for every next hop. It
then has no route to that destination, and the traffic that reaches it counts
as path loss.
