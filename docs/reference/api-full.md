<!-- markdownlint-disable MD007 MD032 MD029 MD050 MD004 MD052 MD012 -->

# Python API (generated)

This page lists the public names of each module with their docstrings. The [Python API](api.md) guide explains by topic how to use them.

## ngraph

### ngraph.CallValues

Delivery, loss and forwarding changes from the last engine call, by case and row.

Traffic amounts count units of `q`. `delivery_delta` is the change in
delivery attributable to the call.

**Attributes:**

- `delivered` (NDArray[np.int64])
- `undelivered` (NDArray[np.int64])
- `delivery_delta` (NDArray[np.int64])
- `source_drops` (NDArray[np.int64])
- `edge_drops` (NDArray[np.object_])
- `routes_changed` (NDArray[np.bool_])
- `weights_changed` (NDArray[np.bool_])
- `reservations_changed` (NDArray[np.bool_])

### ngraph.DeadCap

The share of a top-level forwarding group whose members have all failed.

The router keeps this share, `cap`, for the group and the traffic is lost.

**Attributes:**

- `destination` (int)
- `router` (int)
- `group` (int)
- `cap` (Fraction)

### ngraph.Cells

```python
Cells = NDArray[np.object_]
```

A read-only array by case and row. Each cell holds the reading or `Unavailable`.

### ngraph.EdgeAmount

An amount on one link direction, in units of the quantum `q`.

**Attributes:**

- `edge` (EdgeRef)
- `units` (int)

### ngraph.EdgeValues

Values for link directions, indexed by case, row, link and direction.

`ingress` has the values of the attachments of source pools, indexed by case,
row and position in the `ingress` of the analysis.

**Attributes:**

- `links` (NDArray[np.int64])
- `ingress` (NDArray[np.int64] | None)

### ngraph.FlowAnalysis

Results as arrays that are indexed by case and then by row.

Amounts count units of `q`, so `delivered` times `q` is a rate. The counts of a
case that `failed` marks are not valid, and `failures` gives the reason.

**Attributes:**

- `q` (Fraction)
- `cases` (tuple[Case, ...])
- `workers` (int)
- `failed` (NDArray[np.bool_])
- `failures` (Mapping[int, ForwardingFailure])
- `admission` (tuple[Literal['controlled', 'none'], ...])
- `requested` (NDArray[np.int64])
- `admitted` (NDArray[np.int64])
- `delivered` (NDArray[np.int64])
- `source_drops` (NDArray[np.int64])
- `edge_drops` (NDArray[np.int64])
- `termination` (NDArray[np.int8])
- `ingress` (tuple[SyntheticIngress, ...])
- `outputs` (OutputValues)

### ngraph.Forwarding

The forwarding that a placement installed in one case.

It stays bound to the network of that case and to the traffic it was computed
for. Request it with `Outputs(forwarding=True)`.

**Attributes:**

- `case` (Case)
- `programs` (tuple[Program, ...]) — The forwarding of each row in the case that it was computed for.
- `rows` (tuple[Leaf, ...]) — The placement leaves in result order.

### ngraph.ForwardingFailure

Why a case has no answer.

**Attributes:**

- `kind` (str)
- `message` (str)
- `in_source` (bool) = False

### ngraph.NodeRef

```python
NodeRef = int | PoolHead
```

### ngraph.Outputs

Extra readings to request from `frontend.run`.

A row is a leaf of a placement or a pair of a `max_flow` question. A
question refuses some of the readings that it cannot give and marks others
as `Unavailable`.

- `edge_flows`: the traffic of each row on every link direction.
- `loads`: the traffic on every link direction, by domain or mesh.
- `residual`: the capacity that is left on every link direction.
- `edge_reservations`: the bandwidth that tunnels reserve on every direction.
- `drops_by_edge`: the units that each row loses on every direction.
- `calls`: delivery, loss and forwarding changes from the last engine call,
  as `CallValues`.
- `min_cut`: a minimum cut, for a flow that may be split freely.
- `saturated_boundary_edges`: the full directions that lead out of the part
  of the network that a row's sources can still reach.
- `by_source`: admission, delivery and losses by source, as `SourceFlow`.
- `by_tunnel`: delivery and losses by tunnel, as `TunnelFlow`.
- `plan`: how tunnels were set up, as `TunnelPlan`.
- `cost`: the total path cost of the traffic.
- `cost_distribution`: delivered units by path cost, or for a `max_flow`
  pair the marginal cost of a growing flow.
- `delay_distribution`: delivered units by one-way delay.
- `forwarding`: the installed forwarding, as `Forwarding`. Python only.
- `reference_cost`: the cost of the cheapest path of each placement leaf in
  the healthy network. Python only.

**Attributes:**

- `edge_flows` (bool) = False
- `loads` (bool) = False
- `residual` (bool) = False
- `edge_reservations` (bool) = False
- `drops_by_edge` (bool) = False
- `calls` (bool) = False
- `min_cut` (bool) = False
- `saturated_boundary_edges` (bool) = False
- `by_source` (bool) = False
- `by_tunnel` (bool) = False
- `plan` (bool) = False
- `cost` (bool) = False
- `cost_distribution` (bool) = False
- `forwarding` (bool) = False
- `delay_distribution` (bool) = False
- `reference_cost` (bool) = False

### ngraph.OutputValues

The readings of an analysis, with `None` for those that it does not have.

It can have more than was requested, because the calculation itself needs some.

**Attributes:**

- `edge_flows` (EdgeValues | None)
- `loads` (NDArray[np.int64] | None)
- `scope_loads` (NDArray[np.int64] | None)
- `residual` (EdgeValues | None)
- `edge_reservations` (EdgeValues | None)
- `drops_by_edge` (Cells | None)
- `calls` (CallValues | None)
- `min_cut` (Cells | None)
- `saturated_boundary_edges` (Cells | None)
- `by_source` (Cells | None)
- `by_tunnel` (Cells | None)
- `plan` (Cells | None)
- `cost` (Cells | None)
- `cost_distribution` (Cells | None)
- `forwarding` (tuple[Forwarding | Unavailable, ...] | None)
- `delay_distribution` (Cells | None)

### ngraph.Program

The forwarding that was installed for one row.

**Attributes:**

- `sources` (tuple[NodeRef, ...])
- `destinations` (tuple[int, ...])
- `source_weights` (tuple[tuple[NodeRef, int], ...] | None)
- `tunnels` (tuple[Tunnel, ...])

### ngraph.SourceFlow

Admission, delivery and losses at one source.

**Attributes:**

- `source` (NodeRef)
- `offered` (int | None)
- `admitted` (int)
- `delivered` (int)
- `source_drops` (int)
- `edge_drops` (int)

### ngraph.Tunnel

One tunnel of an installed forwarding. `hops` is `None` if setup failed.

**Attributes:**

- `entry_id` (int)
- `head` (NodeRef)
- `destination` (int | None)
- `local_index` (int)
- `hops` (tuple[EdgeRef, ...] | None)
- `path_cost` (int | None)
- `weight` (int)
- `status` (Literal['up', 'insufficient_bandwidth', 'bound_exceeded', 'failed', 'blackholed'])
- `requested_bandwidth` (int)
- `reserved_bandwidth` (int)
- `planned_bandwidth` (int)

### ngraph.TunnelFlow

What one tunnel was assigned, delivered and lost.

**Attributes:**

- `entry_id` (int)
- `head` (NodeRef)
- `status` (Literal['up', 'insufficient_bandwidth', 'bound_exceeded', 'failed', 'blackholed'])
- `assigned` (int)
- `delivered` (int)
- `total_edge_drops` (int)

### ngraph.TunnelPlan

How the tunnels that one row uses were set up, for all the demands on them.

Only `total_reserved_bandwidth` is the part of the row alone. Costs count physical links.

**Attributes:**

- `design_demand` (int)
- `pairs` (tuple[PairPlan, ...])
- `total_reserved_bandwidth` (int)
- `total_planned_bandwidth` (int | None)
- `total_tunnel_cost` (int | None)
- `headroom_penalty` (int | None)
- `max_lossless_offer` (int | None)

### ngraph.PairPlan

The tunnels of a mesh between one head and tail, for all the demands on them.

`bandwidth` is what they are planned with together, or reserve in a `distributed_te`
mesh. It is less than `design_demand` if some share fits on no path.

**Attributes:**

- `head` (NodeRef)
- `destination` (int)
- `design_demand` (int)
- `tunnel_count` (int)
- `tunnels_up` (int)
- `bandwidth` (int)

### ngraph.Unavailable

Stands in place of a requested reading that has no value, with the reason.

**Attributes:**

- `reason` (Literal['inapplicable', 'failed', 'mixed_cost_dag', 'unsupported_model'])

### ngraph.Case

What one case removes from the network or changes in it.

`nodes`, `links` and `edges` are removed. In `capacities` and `metrics`, the
index of a link changes both directions and a `DirectedLink` only its own, and
one direction may not be named twice in a mapping. `prefix_metrics` adds a cost
to the address of a node, which hop-by-hop shortest paths count only for
traffic to that node. `last_resort` marks elements to use only if there is no
other route. A node there marks its address and not its links.

**Attributes:**

- `nodes` (Sequence[int]) = ()
- `links` (Sequence[int]) = ()
- `edges` (Sequence[DirectedLink]) = ()
- `capacities` (Mapping[int | DirectedLink, Number]) = {}
- `metrics` (Mapping[int | DirectedLink, int]) = {}
- `last_resort` (Elements) = Elements(nodes=(), links=(), edges=())
- `prefix_metrics` (Mapping[int, int]) = {}

### ngraph.CentralizedTE

Paths that a controller computes. Only in a mesh do they become LSPs.

**Attributes:**

- `source_allocation` (Literal['equal', 'weighted', 'optimized'])
- `source_weights` (Mapping[int, int] | None)
- `support` (str | None)
- `prefer_headroom` (bool) = False

### ngraph.DistributedTE

Tunnels that each head routes itself, within limits on cost and bandwidth.

It applies to a mesh with an exact number of tunnels.

**Attributes:**

- `max_metric` (int | None)
- `max_stretch` (int | Fraction | None)
- `min_unreserved_bandwidth` (Number) = 0
- `tie_break` (Literal['fewer_hops', 'higher_capacity', 'higher_available_capacity', 'higher_headroom']) = fewer_hops
- `parallel_edges` (bool) = True

### ngraph.Mesh

A named mesh with a number of tunnels from each head to each tail.

Only centralized routing uses `supports`.

**Attributes:**

- `name` (str)
- `count` (int)
- `routing` (CentralizedTE | DistributedTE)
- `up_to` (bool) = False
- `admission` (Literal['controlled', 'none']) = controlled
- `supports` (Mapping[str, Sequence[DirectedLink]]) = {}
- `traffic_matrix` (Literal['forecast', 'measured']) = measured
- `headroom` (Number) = 1

### ngraph.ControllerGroup

A share of a router's traffic, given to one link direction or to subgroups.

`share` counts relative to the other groups of the same parent.

**Attributes:**

- `share` (Number) = 1
- `edge` (DirectedLink | None)
- `children` (Sequence[ControllerGroup]) = ()

### ngraph.DirectedLink

One direction of a physical link, given by the node that sends.

**Attributes:**

- `link` (int)
- `from_` (int)

### ngraph.DiscardedShare

Units of a demand that went to a branch without a flow, with the reason.

**Attributes:**

- `branch` (tuple[int, ...])
- `units` (int)
- `reason` (str)

### ngraph.EdgeRef

```python
EdgeRef = DirectedLink | SyntheticIngress
```

A direction of a physical link, or the attachment of a source pool.

### ngraph.Elements

A set of nodes, links in both directions (`links`) and single directions (`edges`).

**Attributes:**

- `nodes` (Sequence[int]) = ()
- `links` (Sequence[int]) = ()
- `edges` (Sequence[DirectedLink]) = ()

### ngraph.ExpansionAccounting

How many units of one demand became flows and how many were discarded.

**Attributes:**

- `demand` (str)
- `declared` (int)
- `resolved` (int)
- `discarded` (int)
- `discards` (tuple[DiscardedShare, ...])

### ngraph.Flow

The source and destination nodes of one flow.

Neither end is empty. They have no node in common, unless both are the same
single node.

**Attributes:**

- `sources` (Sequence[int])
- `destinations` (Sequence[int])

### ngraph.ForwardingGroup

The top-level groups among which one router divides its traffic.

**Attributes:**

- `router` (int)
- `groups` (Sequence[ControllerGroup])
- `name` (str | None)

### ngraph.ForwardingModel

The routing and the admission mode of traffic that is not in a mesh.

`routes`, `supports` and `weights` hold the definitions that `routing` names.

**Attributes:**

- `routing` (ShortestPaths | CentralizedTE | PinnedRoutes | PinnedDAG | WCMPController)
- `admission` (Literal['controlled', 'none']) = controlled
- `name` (str | None)
- `routes` (Mapping[str, RouteSpec]) = {}
- `supports` (Mapping[str, Sequence[DirectedLink]]) = {}
- `weights` (Mapping[str, Sequence[tuple[DirectedLink, int]]]) = {}
- `traffic_matrix` (Literal['forecast', 'measured']) = measured
- `headroom` (Number) = 1

### ngraph.InputError

An invalid input, with its `path`, the `reason` and the `value` that was given.

### ngraph.InputPath

```python
InputPath = tuple[str | int, ...]
```

The place of a value: an argument, then field names, keys and positions.

### ngraph.InputTypeError

An input whose value has the wrong Python type.

### ngraph.Leaf

One flow of a demand, with its exact rate and its whole units at scale 1.

**Attributes:**

- `demand` (str)
- `branch` (tuple[int, ...])
- `flow` (Flow)
- `priority` (int)
- `rate` (Fraction)
- `units` (int)
- `forwarding` (ForwardingModel | Mesh)

### ngraph.MaxScaleAnalysis

The scale search of one case and the largest factor that it found to fit.

**Attributes:**

- `scale` (Fraction | None)
- `best_probe` (int | None)
- `stop_reason` (Literal['resolution', 'up_to', 'offer_range', 'unbounded'] | None)
- `history` (tuple[MaxScaleProbe, ...])
- `best` (PlacementAnalysis | None)
- `failure` (ForwardingFailure | None)
- `bound` (Fraction | None)

### ngraph.MaxScaleProbe

One factor that a scale search tried, and what came of it.

**Attributes:**

- `index` (int)
- `scale` (Fraction)
- `outcome` (Literal['feasible', 'infeasible', 'range', 'failed'])
- `totals` (PlacementTotals | None)
- `range_refusal` (RangeRefusal | None)
- `failure` (ForwardingFailure | None)

### ngraph.Number

```python
Number = int | Fraction | float
```

An amount, ratio or factor. A float counts at its exact binary value.

### ngraph.PinnedDAG

Forwarding over one named support, where routers split all sources together.

**Attributes:**

- `support` (str)
- `allocation` (Literal['equal', 'weighted'] | None)
- `edge_weights` (str | None)
- `residual` (ArrayLike | None)

### ngraph.PinnedRoutes

Forwarding over named routes, each of which splits its own traffic.

**Attributes:**

- `routes` (Sequence[str])
- `allocation` (Literal['equal', 'weighted'] | None)
- `edge_weights` (str | None)
- `residual` (ArrayLike | None)

### ngraph.PlacementAnalysis

The result of a placement. Its rows are the leaves of the demands.

Priorities are placed in order, and each one uses the capacity and the
reservable bandwidth that the earlier ones left. `scopes` are the domains and
meshes for which loads are summed, and `scope_of` gives the scope of each row.

**Attributes:**

- `q` (Fraction)
- `cases` (tuple[Case, ...])
- `workers` (int)
- `failed` (NDArray[np.bool_])
- `failures` (Mapping[int, ForwardingFailure])
- `admission` (tuple[Literal['controlled', 'none'], ...])
- `requested` (NDArray[np.int64])
- `admitted` (NDArray[np.int64])
- `delivered` (NDArray[np.int64])
- `source_drops` (NDArray[np.int64])
- `edge_drops` (NDArray[np.int64])
- `termination` (NDArray[np.int8])
- `ingress` (tuple[SyntheticIngress, ...])
- `outputs` (OutputValues)
- `rows` (tuple[Leaf, ...])
- `scale` (Fraction)
- `reference` (NDArray[np.int64])
- `accounting` (tuple[ExpansionAccounting, ...])
- `dead_caps` (NDArray[np.object_])
- `priorities` (tuple[int, ...])
- `scopes` (tuple[ForwardingModel | Mesh, ...])
- `scope_of` (NDArray[np.int64])
- `reference_cost` (tuple[int | None, ...] | None)

### ngraph.PoolHead

The virtual head of a pool of sources.

Demands on the same pair of a mesh share one.

**Attributes:**

- `owner` (int)

### ngraph.RangeRefusal

The amount or sum of capacities that was too large to count in units of `q`.

**Attributes:**

- `path` (InputPath)
- `reason` (Literal['amount', 'capacity_sum'])
- `message` (str)
- `value` (Fraction)
- `q` (Fraction)
- `units` (int)

### ngraph.RouteSpec

A route given by its nodes, by its links or by the name of a support.

A support is a named set of allowed link directions.

**Attributes:**

- `nodes` (Sequence[int] | None)
- `links` (Sequence[int] | None)
- `support` (str | None)
- `head` (int | None)
- `weight` (int) = 1

### ngraph.ShortestPaths

Forwarding over shortest paths, with an equal split by default.

A weighted split uses the link capacities or the weight table that
`edge_weights` names. A router that the table does not list splits
equally, and a router that it lists needs a weight for every next hop,
0 included.

**Attributes:**

- `allocation` (Literal['equal', 'weighted', 'optimized']) = equal
- `source_allocation` (Literal['equal', 'weighted', 'optimized'] | None)
- `edge_weights` (str | None)
- `tie_break` (Literal['fewer_hops', 'higher_capacity', 'higher_available_capacity', 'higher_headroom']) = fewer_hops
- `multipath` (bool) = True
- `parallel_edges` (bool) = True

### ngraph.SyntheticIngress

The connection from the virtual head of a source pool to one of its nodes.

**Attributes:**

- `owner` (int)
- `source` (int)
- `tail` (int | None)

### ngraph.Termination

How the calculation of one row ended.

Read it with `Termination(int(analysis.termination[case, row]))`. `COMPLETE`
means that the whole offer was sent or admitted, which with `admission: none`
does not mean that it arrived. `NO_ROUTE` means that there is no usable path,
`NO_ACTIVE_WEIGHT` that all weights on the usable route are 0, and `EXHAUSTED`
that the network admitted less than the offer or that the offer was unlimited,
as in a `max_flow` question. A row that was not calculated has `NOT_RUN`.

**Members:**

- `NOT_RUN` = -1
- `COMPLETE` = 0
- `NO_ROUTE` = 1
- `EXHAUSTED` = 2
- `NO_ACTIVE_WEIGHT` = 3

### ngraph.UnitRangeError

An amount or a sum of capacities is too large to count in units of `q`.

If the capacities of the network are too large together with the attachments
of a question's source pools, the path is ``("demands", name)``.

### ngraph.WCMPController

A controller that programs weights for shortest paths (weighted ECMP).

`scope` selects whose weights it sets: those of the source routers for each
next hop, those of the source routers by their `forwarding_groups`, or those of
all routers. `igp_domain` and `bgp_edge` are the routers of its domain.

**Attributes:**

- `scope` (Literal['next_hop', 'group', 'all_routers']) = next_hop
- `igp_domain` (Sequence[int]) = ()
- `bgp_edge` (Sequence[int]) = ()
- `forwarding_groups` (Sequence[ForwardingGroup]) = ()

### ngraph.__version__

The version of the loaded NetGraph package, a string.

---

## ngraph.frontend

### ngraph.frontend.LoadSelection

Choose which computed placement cases retain link loads.

Supply one entry per case, ordered by study and then by case. `required`
marks cases to retain when successful. Each integer in `groups` is in
`[0, 2**63)`. `candidates` marks cases to compare within their group. Both
masks accept booleans or 0 and 1. The comparison retains every successful
candidate tied for the largest positive loss in its group.

### ngraph.frontend.RefusedRoute

A rejected BGP announcement that helps explain a missing route to a demand's destination.

The route represents one router and destination. The rejection occurs because the
AS path contains the router's own ASN more times than `allowas_in` allows.

**Attributes:**

- `node` (str)
- `neighbour` (str)
- `destination` (str)
- `as_path` (tuple[int, ...])
- `asn` (int)
- `occurrences` (int)
- `allowas_in` (int)
- `state` (netlab_model.PlanState)
- `others` (int)

### ngraph.frontend.SelectedResult

Placement with retained loads keyed by local case number in each study.

Each retained array is read-only and counts units of `q`. Its axes follow
`request.scope_keys`, `request.network.link_rows` and the link's sending
end, A then B.

**Attributes:**

- `token` (object)
- `q` (Fraction)
- `studies` (tuple[_ResultStudyT, ...])
- `native` (object)
- `evidence` (StaticEvidence | None)
- `load_size_limit` (LoadSizeLimit | None)
- `selected_loads` (tuple[Mapping[int, NDArray[np.int64]], ...]) = ()

### ngraph.frontend.place_tunnels

`place_tunnels(request: netlab_model.Request, topology: collections.abc.Sequence[netlab_model.TopologyEdge], offers: collections.abc.Sequence[netlab_model.TunnelOffer]) -> tuple[netlab_model.Tunnel, ...]`

Compute the tunnels of a controller for all offers together.

`topology` holds the directions the controller knows, with their metrics,
capacities and loads. For each priority, the controller plans on the capacity
left after accounting for the planned bandwidth of earlier meshes and the
measured load of earlier traffic outside the meshes.

A link counts only if both of its directions are known. An offer whose tail
is unreachable produces no tunnel. An offer of zero can still produce tunnels
if its tail is reachable. Each NetLab-Model `Tunnel` groups the LSPs of one
offer that take the same path and lists their numbers in `lsps`.

### ngraph.frontend.refused_routes

`refused_routes(model: netlab_model.Model) -> tuple[ngraph.frontend._refused_routes.RefusedRoute, ...]`

Find representative BGP route rejections, grouped by ASN and `allowas_in` limit.

Check questions that `netlab_model.ask` can bind without other answers. This
skips placements that depend on a `max_scale` answer. For a static question,
check each maintenance state without failures. For a time question, check the
network without maintenance and each task individually in its distinct drain
states.

### ngraph.frontend.run

`run(request: netlab_model.Request, *, workers: int | None = None, outputs: ngraph.Outputs = Outputs(edge_flows=False, loads=False, residual=False, edge_reservations=False, drops_by_edge=False, calls=False, min_cut=False, saturated_boundary_edges=False, by_source=False, by_tunnel=False, plan=False, cost=False, cost_distribution=False, forwarding=False, delay_distribution=False, reference_cost=False), evidence: bool = False, load_selection: tuple[collections.abc.Sequence[int], collections.abc.Sequence[int], collections.abc.Sequence[int]] | None = None) -> netlab_model.Result[netlab_model.ResultStudy]`

Compute a request from `netlab_model.ask` for `netlab_model.attach`.

`workers` limits the number of threads that compute cases in parallel.
`None` sets the limit to the CPU count. Within this budget a controller
failure batch uses at most eight threads. When all priorities use short
native calls per demand, one thread computes the cases to avoid repeated
handoffs of the Python interpreter lock. `outputs` selects extra readings. With
`evidence=True` the result keeps the data that
`netlab_model.project_answers` needs to write an answers document, which
cannot contain installed forwarding.

For a computed placement, `load_selection=(required, groups, candidates)`
selects loads in study and case order. Give boolean or 0/1 flags and group
numbers from 0 to 2**63 - 1. The result's `selected_loads` maps case numbers in each
study to arrays by scope, link and direction. It includes successful
required cases and every candidate tied at its group's largest positive loss.
Requesting all loads with `outputs.loads` keeps those too. Use
`frontend.LoadSelection` to name these three inputs. The return type is
`frontend.SelectedResult`. Outside the controller batch, NetGraph computes
loads for every case and selects readings as each batch of results becomes
available. A large batch can need memory for many more cases than you keep.

**Raises**

- `ngraph.InputError` if an argument is invalid. With `evidence=True`, an
  unsupported publication option also raises this error at `outputs`.
- `netlab_model.Refused` if the model or the question cannot be computed,
  including unsupported readings reported against the question. Its
  `refusals` name the places in the model.

---

## ngraph.logging

### ngraph.logging.get_logger

`get_logger(name: str) -> logging.Logger`

Return the logger named `name` and reset its level to `logging.NOTSET`.

Use a name under `ngraph` to inherit the package's logging level.
The name is passed unchanged to `logging.getLogger`.

### ngraph.logging.setup_root_logger

`setup_root_logger(level: int = 20, format_string: str | None = None, handler: logging.Handler | None = None) -> None`

Configure the `ngraph` logger once.

The first call replaces existing handlers with `handler` (stderr by default),
sets its formatter and sets the logger level. Later calls do nothing.
Records also propagate to the application's root logger.

### ngraph.logging.set_global_log_level

`set_global_log_level(level: int) -> None`

Set the level on the `ngraph` logger and its handlers.

The first call installs the default stderr handler if `setup_root_logger`
has not yet run.

---

## Errors

NetLab-Model reports errors in a model document when it reads the document. [frontend.run](#ngraphfrontendrun) lists the errors that computing a question can raise, and a type of this page raises [InputError](#ngraphinputerror) for an invalid field.
