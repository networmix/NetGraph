# What the static count proves

The [static count](README.md#the-selector) bounds how far whole-unit
splits can move traffic on a fixed set of routes. The split argument
applies to both [current models](../../concepts.md#what-gets-rounded)
and the [reference fixture](README.md#selector-checks). The rounding
allowance depends on which conversion rule is in use.

## Why count directed links?

Fix the sources, destinations and a shared acyclic graph of shortest
routes. Split equally among sources, merge traffic at each router and
split it once among the outgoing members. The *fluid* calculation uses
exact fractions. The whole-unit calculation gives each member the
quotient and awards one extra unit to each of the first few members
until the remainder is spent.

At a split of `n` units over `k` members, let `r = n mod k`.
The first `r` members get `1 − r/k` more than their fluid share and the
others get `r/k` less. The sum of the positive deviations equals the
magnitude of the negative sum. Both equal `r(k − r)/k ≤ k/4`.

For edge `e`, let `f_e` be the fluid fraction crossing it and `L_e(I)`
the whole-unit load for an integer injection `I`. Each split propagates
its deviations along the remaining routes. A member contributes its
deviation times the fraction of traffic from that member that crosses
`e`. This follows by adding incoming deviations in topological order
and dividing by the fan-out before adding the local remainders.
Every fraction lies in `[0, 1]`, so each split contributes at most
`k/4` in absolute value.

Summing gives `|L_e(I) − I f_e| ≤ Γ_P`, where `Γ_P` sums `k/4` over the
source split and router splits. Each source contributes at most once
and each directed edge belongs to at most one router split. Thus
`Γ_P ≤ L/4` for `L` physical nodes plus directed edges.

The [counterexamples](#counterexamples) show why this argument needs a
shared graph and fixed equal splits.

## Theorem A. Delivery of one lossless demand

Assume a nonempty source set, all shares reaching destinations and
positive original capacities `a_e` on all used edges. Round capacities
independently to `C_e` units. Let `a_min` be the smallest used capacity,
`X_c = min(a_e/f_e)` over positive shares and `I*` the largest injection
that fits. For a directly rounded request `V` with `R` units, compare
`A = q min(R, I*)` with `X = min(V, X_c)`.

Let `δ` bound the conversion error in units. Use `δ = 1` for current
models. For the half-up fixture, `n = floor(v/q + 1/2)` gives
`|qn − v| ≤ q/2`, so `δ = 1/2`.

If `q(Γ_P + δ + 1) ≤ p a_min`, then `|A − X| ≤ pX + δq`.
If the request also satisfies `|qR − V| ≤ pV`, the bound is `pX`.

**Proof.** Every integer injection up to `H/q` fits, where
`H = min((a_e − q(Γ_P + δ))/f_e)`. The split bound accounts for
`Γ_P` units and capacity rounding for at most `δ`. Since `X_c ≥ a_min`,
`qI* ≥ H − q ≥ X_c(1 − q(Γ_P + δ + 1)/a_min) ≥ X_c(1 − p)`.
At a fluid bottleneck `b`, `I* f_b − Γ_P ≤ C_b`, giving
`qI* ≤ (a_b + q(Γ_P + δ))/f_b ≤ X_c(1 + p)`.
Taking the minimum with the rounded request gives both claims.
If no edge is used, only request rounding contributes.

The load error at the admitted total `J = min(R, I*)` satisfies
`|q L_e(J) − X f_e| ≤ qΓ_P + f_e|A − X| ≤ 2p a_e + δq`.
For a delivery ratio `D/B` with positive terms and relative errors at
most `p < 1`, the relative error can reach `(1+p)/(1−p) − 1 = 2p/(1−p)`.

## Theorem B. Maximum supported demand in the half-up fixture

The fixture's maximum-supported-demand (MSD) search scales every demand
by the same factor. Assume the fixed equal splits above for every demand.
Let `V_d` be a leaf's fluid rate, `g_e = Σ_d V_d f_e^d` and
`α* = min(a_e/g_e)` over positive loads. Require a finite positive
threshold, finite normal or exact binary64 products, no below-resolution
probe at or below the answer, and a feasible/infeasible bracket of width
at most `alpha_tolerance`.

**Unit-fit lemma.** All requests fit exactly when their full loads sum to
at most `C_e` on every edge. If that sum fits, each successive request
fits on the remaining capacity. Conversely, full delivery requires the
sum to fit. Each quotient/remainder share is nondecreasing in its input,
so this fixed-route feasibility test is monotone. Do not assume this
property for [model scale searches](../../reference/api.md#maximum-scale).

**Error bound.** The rounded root's error is at most half a unit relative
to the computed product. If a parent with error below one unit splits
into `n` equal children, each child's error is at most the parent error
divided by `n` plus `(n−1)/n`. Thus each leaf error is below one unit.
Binary64 multiplication contributes a separate relative error at most
`u = 2^-53`.

For each edge, the split and leaf errors plus capacity rounding cost at
most `q(Σ_d(Γ_d + 1) + 1/2)`, where `Γ_d` is the split bound for demand
`d`. For `k ≥ 1` such demands this is at most `qk(L/4 + 2)`. If that
fits within `p a_min`, every factor up to `α*(1−p)/(1+u)` fits and every
factor above `α*(1+p)/(1−u)` overloads a fluid bottleneck. The bracket
therefore gives `|α_MSD − α*| ≤ α*(p+u)/(1−u) + alpha_tolerance`.
For `p ≤ 1/2`, `(p+u)/(1−u) ≤ p + 2^-52`. The fixture uses this last
expression for its relative allowance.

## Theorem C. One optimized maximum flow

For one flow with optimized source allocation on fixed allowed edges,
integer capacities admit an integral maximum flow. If every positive
capacity satisfies `δq ≤ p a_e`, rounding scales each cut capacity by a
factor in `[1−p, 1+p]`. Taking the minimum cut preserves those bounds.
A finite offer needs the same relative input bound. This proves a bound
on throughput only. Two optimal routes can leave different capacities
for a later demand.

## What the tunnel term protects

Let `t` bound the number of tunnels, with `q t ≤ p c_min` and
`0 < p ≤ 1/2`, where `c_min` is the smallest positive capacity. On full
capacities each positive link holds at least `t/p − δ` units. A controller
can send `1 ≤ K ≤ t` tunnels along one permitted positive-capacity path
with at least `floor((t/p − δ)/K) ≥ 1` unit per tunnel. Maximizing their common
size cannot do worse.

This argument requires a live path and tunnels whose size is limited by
capacity. A design limit, a setup threshold or a larger tunnel count can
change the result.

## Counterexamples

These calculations explain the expected values in [examples.py](examples.py)
and [boundaries.py](boundaries.py). They use the fixture's half-up rule.

### Split and capacity assumptions

- `docs_paths` sends `ceil(floor(I/2)/2)` units over the link of capacity 2.
  At `q = 2^-12` that link holds 8192 units, so the largest injection
  is 32769. In `docs_paths_q1` it holds two, allowing nine units where
  the fluid limit is eight.
- `zero_member` splits over links of capacity 5 and 0. One unit goes to
  the first link, but two would require one on each. Fluid equal splitting
  sends half of any positive amount to the dead link, so its limit is zero.
- `ordered_residual` offers 9.9999 then 10 on capacity 10. At `q = 2^-10`
  the first rounds to 10, leaving zero instead of about 0.0001.
- `large_residual` rounds each of 1,000 requests from 525.5 to 526 units.
  The link holds `10 × 2^16 = 655360` units, leaving 129360 instead of 129860.
- `expanded_leaf` divides a parent volume of 1 into six shares. At `q = 1/8`
  the eight units split as `(2, 2, 1, 1, 1, 1)`. The first share differs
  from 1/6 by 1/12, more than half a unit.
- `supplied_dags` splits 32,384 units among 100 independent route copies.
  Each splits again over 20 edges, the first ten feeding one bottleneck.
  The 84 copies receiving 324 send 164 there and the other 16 send 163.
  That fills `84 × 164 + 16 × 163 = 16384` units. One more input unit
  overflows it. At `q = 2^-14` delivery is 253/128 against a fluid 2.

### Forwarding and admission

- `te_link` has a single route. Half-up conversion of `1.00015 × 4096`
  gives a maximum flow of 4097 units. Rounding down would give 4096.
- `validation_case` has one bidirectional link, so explicit weights need
  two entries. With both weights set to 1, all 100 units fit. A single
  entry fails validation before routing.
- `weighted_lossy` offers `V = 1000 × 24002 + 19 × 24001` at weights
  `(1000, 1, …, 1)`. Each small link rounds from 24000.5 to 24001 and
  carries its full share. Fluid delivery is `1000V/1019 + 19 × 24000.5`,
  leaving a difference of 57361/2038 units.
- `lossy_sharing` offers `(5, 1, 1)` on capacity 3. The three largest
  quotients are 5, 5/2 and 5/3. All three units go to the first demand,
  while proportional sharing gives `(15/7, 3/7, 3/7)`.
- `controller` rounds capacities 30.0007 and 10 to 30 and 10 at `q = 1`,
  giving weights 3:1. At `q = 2^-10` the counts 30721 and 10240 have
  no common factor, so changing the unit changes the forwarding weights.
- `tunnel_threshold` divides `8 + 2^-12` between two tunnels on capacities
  6 and 4. Each exact request exceeds 4, so only the first tunnel comes
  up and carries 6. At `q = 2^-11` the rounded total of 16385 splits into
  8193 and 8192. Both fit and deliver `8 + 2^-11`. At the coarser
  `q = 2^-10`, each asks for 4096 units and delivery is 8, closer to 6.
- `later_count` has eight units for one tunnel. Increasing the count to
  sixteen makes the common integer size `floor(8/16) = 0`.

### Inputs and search limits

- `scaled_product` multiplies `2^28 + 1` by `1 − 2^-28 + 2^-53`.
  The exact product exceeds `2^28` by `234881025/2^53`, less than half
  the spacing above it. Binary64 rounds to `2^28`, already a whole number
  of units at `q = 2^-31`. The conversion error is zero, but at `p = 2^-57`
  the product error exceeds `pV + q/2` for exact product `V`.
- `finite_offer` limits capacity 100 to an offer of 1 at `q = 2^-9`,
  giving 512 units instead of 51200. In `later_offer` the new offer
  of 1/128 at `q = 1/32` is only a quarter unit and rounds to zero.
- `floor_input` converts `2^-40` at the smallest `q = 2^-32` to 1/256
  of a unit. Rounding to zero loses the entire input.
- `range` has two links of capacity `2^41`. At `q = 2^-19` their four
  directions total `4 × 2^60 = 2^62` units. Doubling `q` makes them fit,
  but `q / (2 × 0.001)` exceeds the target 0.001.
- `msd_limit` caps the search at 1 for an offer of 1 on capacity 10.
  The cap stops the search at 1 before it can bracket the threshold 10.
