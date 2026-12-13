# Choosing the bandwidth quantum from a static count

## Why a static count

NetGraph chooses the bandwidth unit `q` once per question. Remainders
from many equal splits can land on the same bottleneck. A local bound
at each split misses this effect. Counting all possible splits gives a
common budget for the question's failure cases, even when routes change.

In the [`fanin50` fixture](scenarios/fanin50.yml), 50 sources divide traffic among three spines. Each spine
can carry 1. A local bound selects `q = 2^-10` and admits 3,024 units
(2.953125) against a fluid capacity of 3. The [static count](#the-selector)
gives `q = 2^-17` and 393,172 units (about 2.99966).

### Tried and rejected

- **Finest in-range unit.** Finer units can increase the error at a [tunnel setup threshold](PROOFS.md#counterexamples).
- **Per-link counts.** A tighter count for one route graph can become invalid when a failure changes the routes.
- **Per-case recount.** Propagating split bounds through every case and search probe dominated computation on DC-BB and leaf-spine workloads.
- **Exact fractions.** Successive splits can grow denominators without bound and require rational arithmetic throughout the flow engine.
- **Certified floating point.** Near a tie, routing and admission still require interval refinement or exact arithmetic.

## The selector

Let `L` count physical nodes plus twice the number of physical links,
including disabled elements. Exclude synthetic pool connections. For
each group placed together, count the following.

- `k` counts resolved leaves with controlled admission, equal shortest-path
  splits and equal source shares. For recorded tables, count the replay
  leaves instead.
- `t` counts declared tunnels across all selected heads. Use the limit for
  `up_to`. Count a source pool as one head. Count selected sources before
  filtering out unreachable ones.

Take the largest of `L/4 + 2` and each group's
`max(k, 1) × (L/4 + 2) + t`. Call this count `Γ`. The
[split proof](PROOFS.md#why-count-directed-links) explains the `L/4`
term. The extra two units cover capacity rounding and whole-unit admission.

Let `p` be the precision target, `v_min` the smallest positive prepared
bandwidth input and `c_min` the smallest positive directional capacity.
Use demand rates before dividing them into leaves. Include capacities,
offers, tunnel designs and minimum unreserved bandwidth in the input minimum.

1. Bound `q` by `p × v_min` for input conversion and by `p × c_min / Γ`
   for splits. Omit a bound whose minimum is absent.
2. Select the largest power of two from 2⁻³² through 2³² within both
   bounds. Use 2³² if neither exists and 2⁻³² if no value fits.
3. If an amount or the augmented directed capacity sum reaches 2⁶² units,
   double `q` until the range check passes. A declared `q` must pass
   without adjustment. Refuse a positive capacity smaller than one unit
   or a sum that cannot fit at any supported resolution.

`target_met` compares `max(q / v_min, qΓ / c_min)` with `p`, omitting
absent terms. It is true when both terms are absent. A delivery guarantee
also needs the [assumptions of the proof](PROOFS.md).

## Selector checks

The [independent reference](reference.py) uses the same count with the
0.26.0 fixture's binary64 inputs and half-up rounding. Its conversion
error is at most `q/2`, so its input bound is `2p × v_min`. In
[current models](../../concepts.md#what-gets-rounded), rounding capacity
down and required amounts up can move an input by nearly `q`.

- `readme` has 12 nodes, 18 links and one equal-split demand. With
  `L = 48`, `Γ = 14`, `c_min = 50` and `p = 0.001`, the split bound
  gives `q = 2^-9`. Counting each link once would give `2^-8`.
- `square_mesh` has four nodes and six links. The 12 ordered pairs give
  `Γ = 12 × (16/4 + 2) = 72`. At capacity 1 this selects `2^-17`.
  Counting a single declaration would select `2^-13`.
- `set_uses` has two nodes, one link of capacity 1 and two leaves.
  At `p = 1/4`, simultaneous use alone gives the floor `Γ = 3` and
  `q = 1/16`. Explicitly preparing the set doubles the count to 6 and
  halves `q` to 1/32.
- `binary64_precision` uses capacity 10 and `Γ = 3`. Binary64 `0.3`
  is below 3/10, so `p × 10/3 < 1` selects 1/2. Exact 3/10 selects 1.
- `selected_tunnel_endpoints` has three nodes and one unit-capacity
  link from S1 to T. With `p = 1/2` and 16 tunnels per head, S1 gives
  `Γ = 13/4 + 16 = 77/4` and `q = 1/64`. Selecting unreachable S2 too
  gives `Γ = 141/4` and `q = 1/128`. Only S1 sends in either case.
- `fanin50` has `L = 360` and `Γ = 92`. At `q = 2^-17` the first spine
  carries `22 × 2622 + 28 × 2621 = 131072` units. One more remainder
  would overflow it. The largest total is `50 × 7863 + 22 = 393172`.
  At `q = 2^-10` the same calculation gives `24 × 21 + 26 × 20 = 1024`
  on that spine and `50 × 60 + 24 = 3024` in total.
- `input_rounding` has capacity 100 and an offer of 1.0156. The input
  bound selects `2^-9`, giving 520 units. Capacity alone would select
  `2^-5` and round the same offer to 32 units.
- `tunnels_p01` has 12 heads with 16 tunnels each. Adding 192 to the
  floor of 12 selects `2^-8` at `p = 0.1` on capacity 10. Without the
  tunnel term, `q = 2^-4` would leave only 160 units for 192 tunnels.
- `dcbb12` has 3,077 nodes, 20,992 links and two demands. With
  `Γ = 45069/2` and `c_min = 400`, the split bound selects `2^-16`.
  The bottleneck capacity divided by its fluid load is
  `28800/3125 = 1152/125`. Applying the [MSD bound](PROOFS.md#theorem-b-maximum-supported-demand-in-the-half-up-fixture)
  and bisecting to a gap of 0.01 gives possible lower endpoints
  `589/64`, `1179/128` and `295/32`.
- `unbounded` has no positive inputs. Both bounds are absent, so the
  selector starts at `2^32` and `target_met` is true.

## Check a fixture change

Run the independent checks from the repository root with Python's
standard library.

```sh
python -B docs/design/static-q/examples.py reference
python -B docs/design/static-q/examples.py plants
python -B docs/design/static-q/examples.py mutants
```

`reference` compares computed and hand-derived values. `plants` checks
that wrong expected values fail. `mutants` changes one rule at a time
and checks that a case detects it. Each mode exits nonzero on a mismatch.
See [examples.py](examples.py) for the network cases and
[boundaries.py](boundaries.py) for the [counterexamples](PROOFS.md#counterexamples).

The DC-BB case has two inputs. The native solver reads the compressed
[scenario](scenarios/dcbb12.yml.gz). The independent calculation reads
the [expanded graph](fixtures/dcbb12.graph.json.gz) so that it does not
depend on the scenario reader. If the scenario changes, verify the
expanded node and link order, capacities and costs before updating the
digests in `examples.py`. Hash the decompressed YAML and the compressed
graph. The optional native comparison requires this directory in a
NetGraph 0.26.0 checkout with NetGraph-Core 0.12.0 installed.
