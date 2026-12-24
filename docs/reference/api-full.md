<!-- markdownlint-disable MD007 MD032 MD029 MD050 MD004 MD052 MD012 -->

# Python API (generated)

The public names in each module are listed in its `__all__` and documented in its docstrings. The [Python API](api.md) guide shows the API by task, with examples.

## ngraph

### ngraph.CallValues

Readings of the action that produced each case and row.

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

The share reserved for a top-level group with no live member at a router.

**Attributes:**

- `destination` (int)
- `router` (int)
- `group` (int)
- `cap` (Fraction)

### ngraph.Cells

```python
Cells = NDArray[np.object_]
```

Read-only case-by-row cells, each containing the requested value or Unavailable.

### ngraph.EdgeAmount

An amount at one directed edge, in units of the analysis quantum.

**Attributes:**

- `edge` (EdgeRef)
- `units` (int)

### ngraph.EdgeValues

Directed values in case, row, link and direction order.

**Attributes:**

- `links` (NDArray[np.int64])
- `ingress` (NDArray[np.int64] | None)

### ngraph.FlowAnalysis

Read flow arrays by case, then by row.

Multiply the integer counts in `delivered` by `q` to get rates.
Check `failed` and `failures` before using a case's counts.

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

A retained installation, bound to its source graph and injections.

**Attributes:**

- `case` (Case)
- `programs` (tuple[Program | Unavailable, ...]) — The public program of each row on the source case.
- `rows` (tuple[Leaf | Flow, ...]) — The placement leaves or capacity pairs in result order.

### ngraph.ForwardingFailure

The kind and diagnostic of a case with no answer.

**Attributes:**

- `kind` (str)
- `message` (str)
- `in_source` (bool) = False

### ngraph.NodeRef

```python
NodeRef = int | PoolHead
```

### ngraph.Outputs

Request additional results from `frontend.run`.

For placement, `cost_distribution` counts delivered units by path cost
and `delay_distribution` by one-way delay. For independent capacity
pairs, `cost_distribution` can give marginal costs. Use `reference_cost`
for each computed placement leaf's least healthy path cost.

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

Native readings retained for the calculation. Absent readings are `None`.

The solver can retain extra fields for accounting, bounds or publication.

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

Public description of the program installed for one row.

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

One installed path entry, with no hops if setup failed.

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

Carried amounts and losses of one installed path entry.

**Attributes:**

- `entry_id` (int)
- `head` (NodeRef)
- `status` (Literal['up', 'insufficient_bandwidth', 'bound_exceeded', 'failed', 'blackholed'])
- `assigned` (int)
- `delivered` (int)
- `total_edge_drops` (int)

### ngraph.TunnelPlan

Setup of one row's tunnels, with costs over physical links only.

**Attributes:**

- `tunnels_per_head` (int)
- `design_demand` (int | None)
- `design_by_head` (tuple[tuple[NodeRef, int], ...])
- `total_reserved_bandwidth` (int)
- `heads_with_capacity` (tuple[NodeRef, ...] | None)
- `insufficient_resolution` (bool | None)
- `max_fractional_bandwidth_per_tunnel` (Fraction | None)
- `max_bandwidth_per_tunnel` (int | None)
- `planned_bandwidth_per_tunnel` (int | None)
- `total_planned_bandwidth` (int | None)
- `total_tunnel_cost` (int | None)
- `headroom_penalty` (int | None)
- `max_lossless_offer` (int | None)

### ngraph.Unavailable

Why a requested reading does not have a value.

**Attributes:**

- `reason` (Literal['inapplicable', 'failed', 'mixed_cost_dag', 'unsupported_model'])

### ngraph.CapacityAnalysis

Independent capacity answers indexed by case and endpoint pair.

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
- `rows` (tuple[Flow, ...])

### ngraph.Case

Exclude physical elements, reduce capacities or change routing preferences.

A link key changes both directions. A DirectedLink key changes just that
direction. A direction cannot be named twice in one mapping.
Hop-by-hop shortest paths add prefix metrics only at the destination.
A node in last_resort marks its prefix; directions are marked separately.

**Attributes:**

- `nodes` (Sequence[int]) = ()
- `links` (Sequence[int]) = ()
- `edges` (Sequence[DirectedLink]) = ()
- `capacities` (Mapping[int | DirectedLink, Number]) = {}
- `metrics` (Mapping[int | DirectedLink, int]) = {}
- `last_resort` (Elements) = Elements(nodes=(), links=(), edges=())
- `prefix_metrics` (Mapping[int, int]) = {}

### ngraph.CentralizedTE

Centralized routing, with LSPs only when used in a mesh.

**Attributes:**

- `source_allocation` (Literal['equal', 'weighted', 'optimized'])
- `source_weights` (Mapping[int, int] | None)
- `support` (str | None)
- `prefer_headroom` (bool) = False

### ngraph.DistributedTE

Constraint-based routing for an exact-count mesh.

**Attributes:**

- `max_metric` (int | None)
- `max_stretch` (int | Fraction | None)
- `min_unreserved_bandwidth` (Number) = 0
- `tie_break` (Literal['fewer_hops', 'higher_capacity', 'higher_available_capacity', 'higher_headroom']) = fewer_hops
- `parallel_edges` (bool) = True

### ngraph.Mesh

A named counted TE forwarding declaration. Only centralized TE reads supports.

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

A member edge or a subtree and its share within its parent.

**Attributes:**

- `share` (Number) = 1
- `edge` (DirectedLink | None)
- `children` (Sequence[ControllerGroup]) = ()

### ngraph.DirectedLink

A physical link and the node from which the traffic is sent.

**Attributes:**

- `link` (int)
- `from_` (int)

### ngraph.DiscardedShare

A branch that received units but did not resolve to a flow.

**Attributes:**

- `branch` (tuple[int, ...])
- `units` (int)
- `reason` (str)

### ngraph.EdgeRef

```python
EdgeRef = DirectedLink | SyntheticIngress
```

An edge's physical direction or a pool attachment.

### ngraph.Elements

Physical nodes, whole links and individual sending directions.

**Attributes:**

- `nodes` (Sequence[int]) = ()
- `links` (Sequence[int]) = ()
- `edges` (Sequence[DirectedLink]) = ()

### ngraph.ExpansionAccounting

Whole units declared, resolved and discarded for one demand.

**Attributes:**

- `demand` (str)
- `declared` (int)
- `resolved` (int)
- `discarded` (int)
- `discards` (tuple[DiscardedShare, ...])

### ngraph.Flow

Ordered physical endpoints of a demand leaf or query row.

The nonempty sets are disjoint, or both name the same single node.

**Attributes:**

- `sources` (Sequence[int])
- `destinations` (Sequence[int])

### ngraph.ForwardingGroup

The root groups of one router.

**Attributes:**

- `router` (int)
- `groups` (Sequence[ControllerGroup])

### ngraph.ForwardingModel

Routing and admission for traffic not laid out as a mesh.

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

An input refusal with the argument path, reason and original value.

### ngraph.InputPath

```python
InputPath = tuple[str | int, ...]
```

An argument followed by field names, mapping keys and sequence positions.

### ngraph.InputTypeError

An input refusal caused by a value of the wrong Python type.

### ngraph.Leaf

One resolved flow, with its exact share and the whole units at scale one.

**Attributes:**

- `demand` (str)
- `branch` (tuple[int, ...])
- `flow` (Flow)
- `priority` (int)
- `rate` (Fraction)
- `units` (int)
- `forwarding` (ForwardingModel | Mesh)

### ngraph.MaxScaleAnalysis

A search on one case, reporting the greatest fitting factor on the declared grid.

**Attributes:**

- `scale` (Fraction | None)
- `best_probe` (int | None)
- `stop_reason` (Literal['resolution', 'up_to', 'offer_range', 'unbounded'] | None)
- `history` (tuple[MaxScaleProbe, ...])
- `best` (PlacementAnalysis | None)
- `probes` (Mapping[int, PlacementAnalysis] | None)
- `failure` (ForwardingFailure | None)
- `bound` (Fraction | None)

### ngraph.MaxScaleProbe

One exact trial scale and its totals, range refusal or placement failure.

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

An amount, ratio or factor. A float denotes the exact binary64 value it holds.

### ngraph.PinnedDAG

One named support shares a split context across all sources.

**Attributes:**

- `support` (str)
- `allocation` (Literal['equal', 'weighted'] | None)
- `edge_weights` (str | None)
- `residual` (ArrayLike | None)

### ngraph.PinnedRoutes

Each named route has its own split context.

**Attributes:**

- `routes` (Sequence[str])
- `allocation` (Literal['equal', 'weighted'] | None)
- `edge_weights` (str | None)
- `residual` (ArrayLike | None)

### ngraph.PlacementAnalysis

Placement with independently indexed rows, priorities and load scopes.

Each priority uses the service and reservable bandwidth left by earlier
installations.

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

The head of a pool, shared by claims on the same placement mesh pair.

**Attributes:**

- `owner` (int)

### ngraph.RangeRefusal

The amount or graph capacity sum that exceeded the units domain.

**Attributes:**

- `path` (InputPath)
- `reason` (Literal['amount', 'capacity_sum'])
- `message` (str)
- `value` (Fraction)
- `q` (Fraction)
- `units` (int)

### ngraph.RouteSpec

One physical node path, link path or named support.

**Attributes:**

- `nodes` (Sequence[int] | None)
- `links` (Sequence[int] | None)
- `support` (str | None)
- `head` (int | None)
- `weight` (int) = 1

### ngraph.ShortestPaths

Route on shortest paths with equal, weighted or optimized allocation.

Equal splitting is the default. Weighted splitting uses link capacities
or a named set of edge weights. A router that the set does not list
splits equally. A router that it lists needs a weight for every next hop,
0 included.

**Attributes:**

- `allocation` (Literal['equal', 'weighted', 'optimized']) = equal
- `source_allocation` (Literal['equal', 'weighted', 'optimized'] | None)
- `edge_weights` (str | None)
- `tie_break` (Literal['fewer_hops', 'higher_capacity', 'higher_available_capacity', 'higher_headroom']) = fewer_hops
- `multipath` (bool) = True
- `parallel_edges` (bool) = True

### ngraph.SyntheticIngress

An ingress pool's attachment to a physical source node.

**Attributes:**

- `owner` (int)
- `source` (int)
- `tail` (int | None)

### ngraph.Termination

Outcome of one row in a flow analysis.

Read the code as `Termination(int(analysis.termination[case, row]))`.
`NOT_RUN` marks a row that was never evaluated.

**Members:**

- `NOT_RUN` = -1
- `COMPLETE` = 0
- `NO_ROUTE` = 1
- `EXHAUSTED` = 2
- `NO_ACTIVE_WEIGHT` = 3

### ngraph.UnitRangeError

The rounded amount or capacity sum reached the units bound at q.

A roster graph whose augmented capacity sum is too large at the chosen
quantum is refused at ``("demands", name)``.

### ngraph.WCMPController

Program weighted shortest paths for a roster.

**Attributes:**

- `scope` (Literal['next_hop', 'group', 'all_routers']) = next_hop
- `igp_domain` (Sequence[int]) = ()
- `bgp_edge` (Sequence[int]) = ()
- `forwarding_groups` (Sequence[ForwardingGroup]) = ()

### ngraph.__version__

The version of the loaded NetGraph package, a string.

---

## ngraph.frontend

### ngraph.frontend.available_capacities

`available_capacities(model: netlab_model.Model, case: netlab_model.CaseRows, q: int | fractions.Fraction | float, capacities: collections.abc.Iterable[tuple[int, int | fractions.Fraction]] = ()) -> tuple[tuple[fractions.Fraction, fractions.Fraction], ...]`

Read the capacity that a case leaves in each direction, as a placement uses it.

`max_utilization` divides the load of a direction by this capacity. The
live circuits of a link keep their share of its capacity, rounded down to
whole units of the answer's quantum `q`. A direction has zero if the case
takes away its link, one of its ends or the direction itself, or drops the
traffic there. Add the elements under a hard drain to `case`.

In a time run a campaign can give links another capacity than the model
writes. `case` does not show that. For the state of such a run also pass its
`EffectiveTimeCase.capacities`, pairs of a link row and its capacity now, or
those links are read with the capacity of the model.

The pairs of the result follow `link_rows` of
`netlab_model.resolved_network`. Each gives the direction from `end_a`, then
from `end_b`, in the model's unit of rate.

**Raises**

- `ngraph.InputError` for an invalid quantum or a positive capacity below it.
- `ngraph.InputError` for a noninteger row in `capacities`, or one `link_rows` lacks.
- `ngraph.InputError` for a row in `capacities` that is given twice.
- `ngraph.InputError` for a new capacity that is negative or not finite.

### ngraph.frontend.place_tunnels

`place_tunnels(request: netlab_model.Request, topology: collections.abc.Sequence[netlab_model.TopologyEdge], offers: collections.abc.Sequence[netlab_model.TunnelOffer]) -> tuple[netlab_model.Tunnel, ...]`

Place the tunnels of every offer together, as a placement question does.

``topology`` holds the directions the controller knows, with their metrics
and capacities. As in an IGP, a link counts only if both directions are known.
An offer of zero gets tunnels too. An offer whose tail cannot be reached gets
none. Tunnels of one offer on the same path become one with their total weight.

### ngraph.frontend.run

`run(request: netlab_model.Request, *, workers: int | None = None, outputs: ngraph.Outputs = Outputs(edge_flows=False, loads=False, residual=False, edge_reservations=False, drops_by_edge=False, calls=False, min_cut=False, saturated_boundary_edges=False, by_source=False, by_tunnel=False, plan=False, cost=False, cost_distribution=False, forwarding=False, delay_distribution=False, reference_cost=False), evidence: bool = False) -> netlab_model.Result[netlab_model.ResultStudy]`

Compute a request from `netlab_model.ask` for `netlab_model.attach`.

Set `workers` to a positive thread count or leave it at `None` to use
the CPU count. Select extra readings with `outputs`. Use `evidence=True`
to retain the data needed by `netlab_model.project_answers`. A raw
forwarding installation cannot be published.

**Raises**

- `ngraph.InputError` for invalid arguments or publication options.
- `netlab_model.Refused` for errors located in the model.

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

Typed constructors identify invalid fields in their exceptions. The model reader in NetLab-Model reports invalid model documents. See [frontend.run](#ngraphfrontendrun) for errors when computing a question.
