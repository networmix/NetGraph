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
| NG-10 | Evaluate cases with reduced link capacities on separate graphs at the prepared resolution. Compute saturation at each row’s snapshot under the delivery case. | NG-9 | [Python API](reference/api.md#failure-cases) | implemented | [Capacity arrays and installed forwarding](../tests/analysis/test_typed_capacity.py) |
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

- **Reuse an ECMP forwarding DAG across probes of one failure state.** With 61 searches on a 0.01 grid,
  `max_scale` made 305 calls to `place_cases` (183 for estimates and 122 for checks). They took 1.67 of 12.15
  command CPU seconds, an upper bound of 13.7% savings even if all probe work inside those calls disappeared.
  Start in `ngraph/analysis/placement_batch.py` with `ecmp_scale_hint` and `ecmp_probe` for uncontrolled
  shortest paths. Measure DAG preparation separately. Reuse it only while topology, costs, exclusions and
  destinations agree. Retain the grid, rounding, search history, first error and full evidence at the winning point.
- **Keep multi-end flows in a placement batch.** One two-source `combine` flow among 1,406 demands sent all
  25 cases through `_compute_case` in an ECMP study. Those calls cost 0.58 of 3.71 command CPU seconds.
  Less than 16% can be saved there, since routing and contention still have to be solved. Start with two
  sources and one destination at the roster check in `ngraph/frontend/_placement_cases.py`. Compare each
  end's allocation, whole-unit remainders, competition for shared capacity, failed endpoints and loss causes
  against the general solver before adding more destinations. Keep `max_flow` separate.

- **Path costs for hop-by-hop tables and replay**: attribute final delivered units to actual path costs
  for mixed-cost DAGs, WCMP controller tables, and native or recorded replay. Start when a study needs
  this reading on one of those forwardings. The [placement tests](../tests/analysis/test_final_path_attribution.py)
  show that final directed loads and source delivery suffice for the tested WCMP tree and installed shortest
  paths; installed explicit paths and optimized shortest paths keep delivery by entry. Pinned split supports
  need Core to keep delivery and carried units by route. After a merge and split, attribution depends
  on whether computed forwarding fixes how arrivals pair with departures. Refuse an undetermined histogram.
  [Recorded replay](../tests/frontend/test_recorded_path_attribution.py) keeps each walk's final units per
  directed link but publishes them summed over demands. It does not accumulate cost along each walk.
- **Path delays for other forwarding modes**: Enable WCMP and installed forwarding
  after testing the installed program and final delivery for each mode. Recorded-table
  replay needs final directed loads published separately for each demand leaf, and
  pinned split supports need final delivery and carried units per route from Core.
- **The refused BGP route behind each loss**: `refused_routes` reads a model without failures. For a failure case the
  answer has only `lost_path`, which does not tell a missing link from a route that a router refused because of its own
  AS number. `_Settled` in `ngraph/frontend/_refused_routes.py` already finds the route for one state. A record for each
  case needs a place in the answer of NetLab-Model, and one for each time the same reading from NetLab-Sim. Worth doing
  when a study with a limit on `allowas_in` has to explain losses after failures.
- **Delay verdicts with an uncertain count**: A question can be refused even when every feasible reading
  gives the same verdict. If 95 units arrive at 3 ms and a further four can contribute zero to two within
  5 ms, between 95 and 97 of 99 are within 5 ms. The 95% bound always holds, but is refused today.
  The two counts in an `ambiguous` refusal can be interior values. One example shows 1 and 2 within
  the bound while the feasible counts run from 0 to 3. Agree a result contract
  with NetLab-Model for proven group bounds `L ≤ within ≤ U`. The bound holds when `L` meets the
  required share. It is violated when `U` falls below that share. A threshold between them still
  requires a refusal.
- **Exact delay counts beyond the current projection**: A split after a merge can report `not-covered`
  even when the data settle the count. The current projection passes classes through parallel
  directions that carry the whole input, share a next node and add equal delay. To extend this rule, prove
  that every unit entering the split reaches delivery with the same added delay. Loss at the split
  or farther along can hide which units arrived. Changing those refusals to counts requires agreement
  with NetLab-Model.
- **Unexercised input and forwarding errors**. Identify refusals that lack a test case. Exercise each
  reachable refusal and remove only branches proved unreachable. Preserve the public error for valid
  refusal paths.
- **An agent skill for `ngraph run` and the Python API**. Teach agents to write NetLab-Model files, run and inspect
  them with the CLI, and answer questions with `netlab_model.ask`, `ngraph.frontend.run` and `netlab_model.attach`. Keep
  the examples executable against the current entry points when an agent skill is published.
- **Native fixed walks with shared physical direction budgets**: admit recorded-table walks across domain handoffs
  even when a physical router is visited in more than one forwarding context. A compiled walk must charge each used direction
  to its real shared budget. Until then use recorded offers or uncontrolled delivery for such walks.
- **IGP fallback for unestablished LSPs**: instead of dropping the affected traffic at the source, let the
  head forward it with the IGP when the model explicitly chooses that behavior.
- **Combined mesh replay as one claim**: replay a combined demand whose LSP passes another of its tails after
  Core accepts an explicit tunnel path through another destination. Until then, replay refuses when the
  fragments must share a congested direction that carries traffic.
- **Shared links between the tails of combined demands**: a mesh divides a combined demand by the room to each tail on its
  own, and does not see that the ways to two tails can share a link. Three sites are joined in two empty planes with
  links of 100, at metric 1 in the first plane and 2 in the second. Of A–B and A–C with 160 each, 260 of 320 arrive,
  because each counts on the detour in plane 1 over the link that the other one fills. A tail that lies on the way to
  another one is counted twice in the same manner. Dividing each demand on what the earlier ones leave would fix the
  first case, at a cost for each failure case that has to be measured (`_allocations` in `ngraph/analysis/meshes.py`).
  A ban on ways through other tails, for the estimate of the room alone, is no general remedy: it raises what a net of
  six nodes with controlled admission delivers from 39 to 157 of 160, and lowers another one from 160 to 134.
  The count has to know the limit of the LSPs as well. With few LSPs and drained links, more traffic than necessary can
  now cross a drain, or a dearer drained path. Take one LSP for each tail and 50 from S to A or B, with a clear link of
  10 and a drained one of metric 2 to A. If two clear links of 20 and a drained one of metric 90 lead to B, 40 take the
  drained link to B, where 30 over the one to A would do. If the three lead to X instead, X–B has 41 and A only its
  clear link, then 10 to A and 40 to B is the plan that delivers all. A single order of all paths delivered 40 there: it
  counted the room of X–B as used by both clear links, although one LSP can use only one of them.
- **LSPs that are planned for nothing**: a controller lays an LSP for a tail with no share even over a full link, and
  controlled admission then uses it. Of two demands of 10 over a common link of 10, one to T1 and one to T2 or T3, the
  second gets nothing, but 5 once T3 is drained: its traffic then takes the empty LSP into the drained node. Decide
  whether such an LSP is laid, and whether an LSP whose share fits nowhere stays without a path.
- **Common route tie rule across engines**: define this only if engines must produce identical lower-priority
  outcomes. Equal earlier service can use different routes and leave different residual capacities.
- **Offline NetGraph setup**: let `.superset/workspace.sh setup` prepare constrained dependency wheels so a worktree
  prepared once online can run its checks offline, including its required Core package; pursue this when preparing
  workers without network rather than relying on an incidental pip cache.
- **Documented-client gate guidance**. Point maintainers changing public records to the
  [executable examples](../tests/integration/test_documented_clients.py) when documenting the review process.
- **Publishing trigger instructions**. Document the published GitHub release trigger and the manual
  Test PyPI route in the release instructions. A tag alone does not publish the package.
- **In-domain group failure states**: support converged forwarding for `group` scope at a programmed router
  inside the IGP domain without spilling a dead group's cap, dropping unrelated transit traffic or creating a cycle; the
  current explicit refusal stays until a representation can satisfy all three constraints.
- **Threads for capacity questions**. Placement and `max_scale` already use one thread where many short native calls
  would make more threads slower. Compare `max_flow` workloads at several limits before giving them such a rule.
- **Runtime errors identify their question**: attach the question's name to exceptions raised while it runs, preserving
  the original exception type and cause; construction errors already carry locations, and this becomes worthwhile when
  several questions of the same type cannot otherwise be distinguished.
- **Field presence in answers**. If a schema-based check is needed, test whether a property can have
  a valid value before using it to decide which fields can be absent. NetLab-Model validates the
  [answers document](reference/schemas.md).
- **Small-model execution overhead**. Measure fixed topology compilation, construction and export
  costs for small combined demands before choosing a phase to optimize.
- **Optional WCMP weight recipes**: offer clearly named configured or advertised link-bandwidth and
  disjoint-chain-bottleneck recipes alongside controller-derived weights if a model needs them, without treating
  independent next-hop maximum flows as jointly deliverable capacity. A user who wants each router to split by the
  long-haul capacity behind its next hops now computes and writes every weight. Start when NetLab-Model has a field that
  names the recipe.
- **Explain flattened whole-unit groups**: document that flattening nested forwarding-group shares is an approximation
  to nested whole-unit splitting, with an offer of 2 giving flat `[2,0,0]` instead of nested `[1,1,0]`; the
  implementation and regression already distinguish the answers, so the remaining change is an explanation beside the
  group rules, not a native group splitter.
- **Default failure states**. Decide whether placement should return both recomputed and previously
  installed forwarding by default. Reporting both increases computation and the number of result rows.
- **A narrower check for settled BGP**: a case is left open if demands of one priority cross two ASes with meshes in
  opposite order and a link there could lose traffic. The check in `ngraph/frontend/_bgp_history.py` lets each LSP use every
  link, in every direction, that is on some path without a loop between its routers, all at the same time. Two loaded
  regions that are ASes with many rings are therefore nearly always left open. Bounding what several LSPs can carry over
  one link together, from their metrics and the room on it, would answer more. It is worth doing when users ask for such networks.
- **Python work under the interpreter lock**. Measure time waiting for the lock during failure analysis
  on a 96-pod DC-BB model with eight workers. Compare with
  free-threaded CPython 3.14t. CPU time outside Core calls alone cannot establish that the lock limits
  throughput.
- **Reuse of baseline routes**. Evaluate NetGraph-Core's route reuse for controlled equal splits on shortest
  paths. Check how priority turns affect reuse, how to schedule the baseline and how much memory to retain.
  Compare single-worker and parallel placement before enabling it.
- **Precision bounds beyond equal splits**. Find an inexpensive bound for supplied programs with repeated split contexts and for weighted, controller-built or interacting lossy programs, without per-case propagation. Graph counts alone cannot bound repeated contexts (`supplied_dags` in `docs/design/static-q/`).
