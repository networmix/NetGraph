# Roadmap

This page is for maintainers. It is the product's rolling roadmap and the only place that records planned and
deferred work and its state. The user documentation describes what the product does today; nothing on this page is
available until its row says so.

## Status values

**Contract**

- `pending`: the item needs a reviewed design before work starts; the link names the current source.
- `ready`: the linked design holds a reviewed contract for the item.
- `not needed`: the Work cell states the change completely.
- `—`: delivered before this roadmap; the code and user documentation define the behaviour.

**Implementation**

- `planned`: none of the item is in the product.
- `partly implemented`: part of it is; the evidence names which part.
- `implemented`: the item is in the product.

## Maintaining the roadmap

- One row per planned item. IDs never change and are never reused; a split gets new IDs and the old one leaves the
  table. A need in another repository is written `<repository>:<ID>`.
- A row changes in the commit that changes its item: its scope, its needs, its contract or its implementation. Its
  evidence names in-repository witnesses (tests, documents, reports); a row never names the commit that changes it.
- An implemented row may leave the table once a release has shipped it and no row needs it; the repository's changelog
  or its dated history reports keep it.
- Status words live only on this page. Designs state requirements; the changelog or the dated history reports say what
  shipped.
  When this page and a design disagree on order or needs, this page wins; on behaviour, the design wins.
- The page records product facts, not how the work is run: an effort's plans, reviews and CI results stay in its own
  records.
- An item moves from Deferred to Planned on the maintainer's decision, and gets its ID then.

## Planned

| ID | Work | Needs | Contract | Implementation | Evidence |
|---|---|---|---|---|---|
| NG-1 | Answer ordered node, link and directed-edge exclusion cases on one preparation for placement, capacity and maximum scale, with requested outputs and errors that identify the input path. Exclude traffic with failed endpoints from maximum-scale totals. | — | not needed | implemented | [Python API](reference/api.md#failure-cases), [explicit case tests](../tests/analysis/test_explicit_cases.py), [scale queries](../tests/analysis/test_max_scale.py) |
| NG-2 | Answer model placement, capacity, maximum-scale and recorded-table requests. Place each controlled priority by whole-unit turns on actual remaining service and reservable bandwidth. | NG-1, NetLab-Model:M-1 | [Python API](reference/api.md#netlab-model-questions) | implemented | [Front-end tests](../tests/frontend/) |
| NG-3 | Publish NetLab-Model answers with atomic writes, proofs for maximum-scale grid answers and optional delivered path-cost bins. Refuse time questions before solving. | NG-2 | [Answers File](reference/answers.md) | implemented | [CLI tests](../tests/cli/test_cli.py), [answers round trips](../tests/cli/test_answers.py) |
| NG-4 | Use exact amounts for resolution, placement, capacity, maximum scale and network statistics, including exact degrees. Refuse positive capacities below one quantum. Otherwise round available capacity down, and offers, design amounts and minimum unreserved bandwidth up. Use the search quantum in placements that read a scale answer. | NG-3 | [Precision and the choice of q](concepts.md#precision-and-the-choice-of-q) | implemented | [Unit rule tests](../tests/analysis/test_units_rule.py), [inspection statistics](../tests/cli/test_cli.py) |
| NG-5 | Compute WCMP source weights from exact amounts. | NG-4 | [Weight approximation](concepts.md#weight-approximation) | implemented | [Controller tests](../tests/controller/test_all_routers.py) |
| NG-6 | Prepare a typed network from owned columns with directional capacities and metrics and stable indexed identities. | NG-5 | [Network values](reference/api.md#network-values) | implemented | [Column network tests](../tests/analysis/test_typed_network.py), [directional input tests](../tests/analysis/test_directional_inputs.py) |
| NG-7 | Bind disjoint model demand leaves into rosters and split whole units after scaling a demand's rate. | NG-6 | [Model questions](reference/questions.md) | implemented | [Demand tree tests](../tests/analysis/test_demand_trees.py), [preparation and pool tests](../tests/analysis/test_preparation_pools.py) |
| NG-8 | Bind typed forwarding and mesh declarations, routes, supports, weights, controller groups and domain defaults by indexed identities. Share each mesh head–tail LSP set under its members’ common hard restrictions and retain separate demand claims. | NG-7 | [Placement](reference/api.md#placement-and-installed-forwarding) | implemented | [Forwarding tests](../tests/frontend/test_domain_forwarding.py), [mesh placement](../tests/analysis/test_mesh_placement.py) |
| NG-9 | Resolve model endpoints consistently in placement and maximum-flow questions. Enforce routing-domain transit on each flow's own endpoints. | NG-8 | [Python API](reference/api.md#capacity), [Routing-domain transit](reference/api.md#routing-domain-transit) | implemented | [Indexed query tests](../tests/analysis/test_indexed_queries.py), [Transit tests](../tests/analysis/test_transit.py) |
| NG-10 | Evaluate each case with its reduced link capacities at the prepared resolution. Compute saturation at each row’s snapshot under the delivery case. | NG-9 | [Python API](reference/api.md#failure-cases) | implemented | [Capacity arrays and installed forwarding](../tests/analysis/test_typed_capacity.py) |
| NG-12a | Run NetLab-Model questions through the engine and show graph descriptions in model inspection. | NG-10, NetLab-Model:M-5, NetLab-Model:M-6, NetLab-Model:M-7 | [Python API](reference/api.md), [Answers File](reference/answers.md) | implemented | [Model questions](../tests/frontend/test_model_api_boundary.py), [CLI](../tests/cli/test_cli.py) |
| NG-11 | Report engine input errors with a common exception family and an input path. Identify the corresponding model field in the front end. | NG-12a | [Python API](reference/api.md#netlab-model-questions) | implemented | [Engine refusal tests](../tests/analysis/test_exact_number_inputs.py), [Frontend refusal tests](../tests/frontend/test_signed_frontend.py) |
| NG-13 | Document and test the model question API, its result types and CLI examples. | NG-11 | [Python API](reference/api.md), [Model questions](reference/questions.md), [Command Line](reference/cli.md) | implemented | [Executable documentation examples](../tests/integration/test_documented_clients.py), [Answers publication](../tests/cli/test_answers.py) |
| NG-14 | Replay bound forwarding tables in NetGraph, using whole-unit admission on the capture where needed and sharing floored directed capacity on the capture and each target case. | NG-2 | [Recorded forwarding](reference/api.md#placement-and-installed-forwarding) | implemented | [Replay tests](../tests/frontend/test_replay_capacity.py) |
| NG-15 | Read recorded tables through NetLab-Model's public replay plan. | NG-14, NetLab-Model:M-8 | [Recorded forwarding](reference/api.md#placement-and-installed-forwarding) | implemented | [Replay tests](../tests/frontend/test_replay_capacity.py), [table cases](../tests/frontend/fixtures/cases-tables.yaml) |
| NG-16 | Apply per-demand node, link and direction exclusions in placement and maximum scale. Reject conflicting routes and preserve installation restrictions and loss causes in replay. Apply maximum-flow exclusions to every case and the healthy reference. | NetLab-Model:M-15 | [Engine contract](reference/api.md#per-demand-exclusions), [Model questions](reference/questions.md#keep-traffic-off-selected-elements) | implemented | [Engine tests](../tests/analysis/test_demand_exclusions.py), [Frontend tests](../tests/frontend/test_exclusions.py) |
| NG-19 | Resolve static Open/R over the settled link costs supplied by Model. | NetLab-Model:M-22 | [Model questions](reference/questions.md#converged-openr) | implemented | [Open/R receiver tests](../tests/frontend/test_open_r.py) |
| NG-21 | Place each draw of uncertain demand, on paths laid once for each failure state for the forecast with headroom, or for the demand of the draw. | NG-2, NetLab-Model:M-24 | [Paths laid for a forecast](reference/api.md#paths-laid-for-a-forecast), [Model questions](reference/questions.md#draw-uncertain-demand) | implemented | [Engine tests](../tests/analysis/test_forecast_paths.py), [drawn questions](../tests/frontend/test_drawn_demand.py) |
| NG-22 | Compute the settled routes of a BGP domain in placement and scale questions, with a controller placement in each AS. Fail a case that does not settle or could settle in more than one state. | NG-19, NetLab-Model:M-20, NetLab-Sim:BG3, NetLab-Sim:BG4 | [Settled BGP](reference/questions.md#settled-bgp) | implemented | [Comparison with NetLab-Sim](../tests/frontend/test_bgp.py) |

## Deferred

Not scheduled. One entry per item: what it is, and why it is not scheduled or what would make it worth doing.

- **Reuse an ECMP forwarding DAG across scale probes.** Measured while 0.30.0 was prepared, 61 searches on a
  0.01 grid made 305 calls to `place_cases` (183 estimates and 122 checks). They took 1.67 of 12.15 command
  CPU seconds. Removing all work in those calls would save at most 13.7%. Start with [`ecmp_scale_hint` and
  `ecmp_probe`](../ngraph/analysis/placement_batch.py), which call Core for one failure case at a time on
  uncontrolled equal shortest paths. Measure DAG preparation separately. Reuse a DAG only while topology, costs,
  exclusions and destinations agree. Preserve the grid, rounding, probe history, first error and full winning evidence.
- **Batch failure probes for controlled TE in maximum scale.** Eligible single-pair, measured controlled TE without
  tunnels runs the failure cases of a placement together. In [`max_scale`](../ngraph/analysis/max_scale.py) each case
  searches independently and its controlled probes use the general placement solver. On A–B–D and A–C–D with link
  capacities 10 and 12 by branch, metric 1, an A–D offer of 12 and quantum 1, compare the healthy case and single cuts
  of AB and AC with one worker. Placement uses one Core batch. With a scale grid of 0.01 up to 3, controlled TE uses
  six single-case solves and uncontrolled equal shortest paths use 25 single-case Core calls including estimates.
  Try batching ready probes at the same stage when controlled scale studies
  with many failures warrant it. Preserve each case's search order, refusals and winning evidence.
- **Keep multi-end flows in a placement batch.** Measured while 0.30.0 was prepared, one two-source `combine` flow
  among 1,406 demands sent all 25 cases of an ECMP study through `_compute_case`. Those calls took 0.58 of 3.71
  command CPU seconds. Less than 16% can be saved because routing and contention still have to be solved. Start
  with two sources and one destination at the [`placement` roster check](../ngraph/frontend/_placement_cases.py),
  which requires one source and one destination per demand. Compare each end's allocation, whole-unit remainders,
  contention for shared capacity, failed endpoints and loss causes against the general solver before adding more
  destinations. Keep `max_flow` separate.
- **Path costs for hop-by-hop tables and replay.** Attribute delivered units to actual path costs for mixed-cost
  DAGs, WCMP controller tables, and native or recorded replay when a study needs those bins. The
  [placement tests](../tests/analysis/test_final_path_attribution.py) show that final directed loads and source
  delivery suffice for the tested WCMP tree and installed shortest paths. After a merge and split, identical
  final loads can admit different pairings and costs. Refuse an undetermined histogram. Installed explicit
  paths and optimized shortest paths retain delivery by entry. Pinned split supports need Core to supply
  carried and delivered units by route. [Recorded replay](../tests/frontend/test_recorded_path_attribution.py)
  keeps each walk's final units per directed link, publishes them summed over demands and does not accumulate
  the path cost of each walk.
- **Path delays for other forwarding modes.** The [delay publication tests](../tests/frontend/test_delay_publication.py)
  check three `not-covered` reasons. They are `WCMP controller tables are not covered`,
  `installed forwarding replay is not covered` and `recorded-table replay does not expose final path attribution`.
  Test the installed program and final delivery for each mode when a study needs the reading. For recorded replay,
  retain the final walk through delivery and account for final directed loads separately by demand leaf. For pinned
  split supports, obtain carried and delivered units per route from Core and verify their delays before publishing bins.
- **The refused BGP route behind a loss.** [`refused_routes`](reference/questions.md#settled-bgp) reads the healthy model.
  A failure result's `lost_path` cannot distinguish an unreachable link from an announcement refused because it
  contains the router's own ASN. Start with [`_Settled`](../ngraph/frontend/_refused_routes.py), which finds the
  route for one state, when a study using `allowas_in` needs that explanation after failures. Publishing it would
  require a per-case record in NetLab-Model and a corresponding reading from NetLab-Sim at each requested time.
- **Delay verdicts with an uncertain count.** A bound can be refused even when every feasible reading gives the
  same verdict. If 95 units arrive within 4 ms and one or two of the other three are within the bound, 96 or 97 of
  98 are within it and either count meets 95%. [`_project_delay`](../ngraph/analysis/delays.py) returns two
  feasible witnesses for `ambiguous`. In the example recorded in 0.28.0 they are 1 and 2, while the feasible
  counts run from 0 to 3. Agree a result contract with NetLab-Model for proven group bounds `L ≤ within ≤ U`.
  The bound holds if `L` meets the required share and is violated if `U` falls below it. A threshold between
  them still needs a refusal.
- **Exact delay counts beyond the current projection.** Two units arrive at a merge at 1 ms and one at 3 ms in the
  [merge-and-split example](../tests/analysis/test_delay_distribution.py).
  The two units taking the 2 ms exit are always within 5 ms, and the unit taking the 5 ms exit is always outside.
  The bound currently reports `not-covered`. The projection passes classes through parallel directions that
  carry the whole input, share a next node and add equal delay. Extend that rule where every unit entering the
  split is delivered with the same added delay. For other splits, prove the count despite hidden pairings or
  downstream loss before replacing a refusal. Agree any new count guarantees with NetLab-Model.
- **Unexercised input and forwarding errors.** For a model using `centralized_te` without `tunnel_count`,
  [`check_config`](../ngraph/analysis/validation.py) reports
  `CentralizedTE without tunnel_count requires admission=LOSSLESS, got 'none'`.
  Make the refusal suggest the Model spelling `admission: controlled`. Test the diagnostic and
  `domains.net.forwarding.admission` through the public frontend for both placement and maximum scale.
  When touching validation, exercise each reachable refusal in the affected area and preserve its authored place.
  Remove a branch only after proving it is unreachable.
- **An agent skill for `ngraph run` and the Python API.** The [question examples](reference/questions.md) cover
  writing NetLab-Model files, using the CLI and calling `netlab_model.ask`, `ngraph.frontend.run` and
  `netlab_model.attach`. When publishing a skill, teach that workflow with examples checked at the current entry points.
- **Native fixed walks with shared physical direction budgets.** A recorded walk can revisit a physical router in
  two forwarding contexts after a domain handoff. [Replay tests](../tests/frontend/test_replay_capacity.py) cover
  the refusal when capture must compute controlled admission and the supported alternatives of recorded offers or
  uncontrolled capture. Add native support when such a study needs capture admission. Every visit must charge its
  physical direction's shared budget.
- **IGP fallback for unestablished LSPs.** A head can currently report source loss when no LSP is established.
  Let it forward that traffic using the IGP once the model can explicitly request the fallback and define which
  failures trigger it. Retain the source-loss behavior for models without that choice.
- **Combined mesh replay as one claim.** [The crossing-tail replay test](../tests/frontend/test_mesh_placement.py)
  shows a combined demand refused when an LSP passes another tail and its fragments share a congested direction
  that carries traffic. Support that replay once Core accepts an explicit tunnel path through another destination
  as part of one claim. Keep the demand's admission order and shared-capacity charging.
- **Shared capacity between the tails of combined demands.** [`_allocations`](../ngraph/analysis/meshes.py)
  estimates room for each tail separately before laying the LSPs. Two tails can count the same prefix or count
  a tail that lies on the way to another. In a case measured while 0.30.0 was prepared, two disjoint ABC
  triangles had 100-unit links, quantum 1 and one `centralized_te` mesh with `admission: none` and `count: 16`.
  Two `combine` demands offered 160 each from both As to both Bs and to both Cs. With plane metrics 1 and 2 they
  delivered 130 each, 260 of 320. Each counted a detour in the lower-metric plane over the link filled by the other.
  Both demands were fully delivered with equal metrics, `count: 1` or `controlled` with 16 LSPs. Try dividing
  each demand on the residual left by earlier ones, which would fix this case, and measure the extra work per failure.

    In a trial while 0.30.0 was prepared, banning routes through other tails only in the room estimate raised
    delivery from 39 to 157 of 160 in one generated network and lowered it from 160 to 62 of 160 in another.
    The probes used six node names A–F, `controlled`, 16 LSPs, no drains and seeds 173 and 25 respectively.

    The estimate also has to respect the number of LSPs per tail. With one LSP to each tail, a clear link of
    10 to A, two clear links of 20 to B, and drained alternatives at metrics 2 to A and 90 to B, an offer of 50
    sends 10 on the clear link to A and 40 on the costlier drained link to B. It could send 30 on the drained
    link to A and 20 clear to B. If all three routes to B meet at X before a shared last link of 41 and A has only
    its clear link, the current plan delivers all 50. A single order over all paths delivered only 40 in a trial
    while 0.30.0 was prepared. It charged the room on X–B to both clear paths, even though one LSP can only use one.
- **LSPs that are planned for nothing.** In [the drained-tail test](../tests/analysis/test_drain_preferences.py),
  `test_address_marks_do_not_move_a_mesh_claim_to_another_priority`, two 10-unit demands share a 10-unit link.
  With a one-LSP centralized TE mesh and controlled admission, the first demand to T1 gets 10 and the second to
  T2 or T3 gets zero. Marking T3 as last resort changes delivery to 5 each because admission uses the zero-share
  LSP laid to T3 even over a full link. Decide whether to lay that LSP and whether a positive-share LSP that
  finds no room should remain unestablished.
- **Common route tie rule across engines.** Equally good routes for an earlier priority can leave different residual
  capacities for later priorities. Define a shared tie rule when NetGraph and another engine must return
  identical lower-priority results, and compare the actual directed routes as well as total service.
- **Offline NetGraph setup.** [`.superset/workspace.sh setup`](../.superset/workspace.sh) installs dependencies from pip, including
  NetGraph-Core. When worktrees must be prepared without network access, let setup collect a constrained wheel set
  during an online preparation and install from it offline.
- **Documented-client gate guidance.** [Executable examples](../tests/integration/test_documented_clients.py) check
  public records through the Python API and CLI. Link that check from the development guide when documenting how
  public record changes are reviewed.
- **Publishing trigger instructions.** [The workflow](../.github/workflows/publish.yml) publishes to PyPI on a
  published GitHub release and to Test PyPI when selected in a manual dispatch. Record these entry points in
  maintainer instructions so a release can be prepared from the repository. Pushing a tag does not trigger a publish.
- **In-domain group failure states.** [`check_case_tables`](../ngraph/analysis/controller.py) refuses computed
  cases when `group` scope programs a router inside the IGP domain.
  [`test_failure_policy_refuses_igp_programming_at_the_authored_group`](../tests/frontend/test_placement.py)
  checks the diagnostic beginning `forwarding_groups.hop: router X1 is inside routing.igp_domain`.
  Extend the check when a representation can retain a dead group's cap without moving that share to other groups,
  dropping unrelated transit traffic or creating a cycle.
- **Threads for capacity questions.** [`capacity._solve`](../ngraph/analysis/capacity.py) passes its worker
  limit to the solve. Placement and `max_scale` limit the worker count when priorities make many short native calls
  per leaf. Compare `max_flow` workloads at several worker limits before applying a similar rule there.
- **Identify the question and failure case in runtime errors.** Construction errors already carry authored places.
  Add question and case identity to runtime errors so several questions of the same type can be distinguished.
  [`test_contended_combined_crossing_points_to_the_authored_demand`](../tests/frontend/test_mesh_placement.py)
  exercises a replay refusal that points to the demand and omits the case. Different circuit cuts yield the message
  `mesh net/gold: an LSP to tail b passes tail a of the same combined destination. Core cannot replay it as one claim on a congested direction. Ask for the tails as separate demands or exclude the crossing`.
  Bring the study and case identity to [`_placement_failure_error`](../ngraph/frontend/_bridge.py) and preserve
  the authored place, exception type, diagnostic and cause. Delay and missing-weight diagnostics already carry case context.
- **Small-model execution overhead.** A run binds topology and demands, solves, then projects the answer.
  Measure compilation, result construction and answer export separately on small combined demands when fixed
  overhead matters. Optimize the phase that dominates that workload.
- **Shared links in weights from downstream capacity.** When NetLab-Model defines a named recipe for capacity
  beyond the next hop, check that it accounts for overlap. Two next hops that both reach the same 10-unit link
  can each show a maximum flow of 10 on their own, while together they can carry only 10 through that link.
- **Explain flattened whole-unit groups.** [`test_the_flattened_whole_unit_rule`](../tests/controller/test_tables.py) gives two
  whole units to two equal groups, the first with one member and the second with two equal members. Flattening
  the weights to `[2, 1, 1]` delivers `[2, 0, 0]`, while splitting first among groups would deliver
  `[1, 1, 0]`. Explain the approximation alongside the [weight rules](concepts.md#weight-approximation)
  when documenting how nested groups behave.
- **Default failure states.** A placement normally computes forwarding in each failed network. A
  [separate replay question](reference/api.md#replay) uses an earlier installation. Consider returning both by
  default when studies routinely need the comparison and can justify the extra computation and result rows.
- **A narrower check for settled BGP.** [`parts_with_a_way_back`](../ngraph/frontend/_bgp_history.py) looks for an
  LSP installation that can affect its own inputs through losses, as when demands cross two ASes with meshes
  in opposite order and each can cause loss in the other. In regions with rings, many loop-free paths can
  join the same entry and exit routers. The check sums the full offers of LSPs that could use a direction
  even if they cannot all load it at once. Try bounding their joint load from metrics and residual capacity
  when a study needs a currently refused network and has a reproducible case.
- **Python work under the interpreter lock.** [`_placement_workers`](../ngraph/analysis/placement.py) already
  keeps short per-demand native calls on one thread when all priorities use that path. On a 96-pod DC-BB
  model with eight workers, measure time waiting for the lock in failure solving outside the native batch.
  Compare standard and free-threaded CPython 3.14t on the same case roster. Time spent outside Core alone
  cannot establish lock contention.
- **Reuse of baseline routes.** Evaluate reuse of controlled equal-shortest-path programs once Core supports
  `ShortestPathsReuse` to capture a baseline and prune its routes. Check how priority turns affect reuse, when the
  baseline must be scheduled and how much memory it retains. Compare single-worker and parallel placement on
  representative failures.
- **Precision bounds beyond equal splits.** Find an inexpensive bound for supplied programs with repeated split
  contexts and for weighted, controller-built or interacting lossy programs, without per-case propagation. Graph
  counts alone cannot bound repeated contexts, as the [`supplied_dags` example](design/static-q/PROOFS.md) shows.
