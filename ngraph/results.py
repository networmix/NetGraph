"""Owned analysis envelopes, exact reports and normalized questions.

Computational results retain their native lifetime. Native program and source rows
are retained only when requested by the corresponding output option.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import MISSING, FrozenInstanceError, dataclass, field, fields, replace
from enum import IntEnum
from fractions import Fraction
from functools import cache, cached_property
from typing import (
    TYPE_CHECKING,
    ClassVar,
    Generic,
    Literal,
    TypeAlias,
    TypeVar,
    dataclass_transform,
)

import netgraph_core as ngc
from netlab_model import (
    DeliveredByPathCost,
    ForwardingFailure,
    MarginalCurve,
    PlacementTotals,
)

from ngraph._errors import InputPath
from ngraph.model._typed_network import DirectedLink
from ngraph.utils.values import Number

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

    from ngraph.analysis.capacity import CapacityQuery
    from ngraph.analysis.cases import Case
    from ngraph.analysis.controller import ControllerSetup, DestinationTable
    from ngraph.analysis.demands import _Expansion
    from ngraph.analysis.first_hops import FirstHops
    from ngraph.analysis.flow_results import (
        PlacementAnalysis,
        TunnelPlan,
    )
    from ngraph.analysis.meshes import MeshInstall
    from ngraph.analysis.preparation import Prepared
    from ngraph.analysis.topology import _Topology
    from ngraph.model.demand import DemandPolicy, Flow, ForwardingModel, Mesh


@cache
def _record_fields(
    kind: type, flag: Literal["compare", "repr"] | None = None
) -> tuple[str, ...]:
    return tuple(
        item.name for item in fields(kind) if flag is None or getattr(item, flag)
    )


def _compile_init(kind: type):
    """Build a record class's constructor, as ``dataclasses`` would write it."""
    names, defaults = [], {}
    for item in fields(kind):
        assert item.default_factory is MISSING and not item.kw_only, item.name
        if item.default is not MISSING:
            defaults[f"_default_{item.name}"] = item.default
            names.append(f"{item.name}=_default_{item.name}")
        else:
            names.append(item.name)
    body = [f"    _set(self, {f.name!r}, {f.name})" for f in fields(kind)]
    if hasattr(kind, "__post_init__"):
        body.append("    self.__post_init__()")
    namespace = {"_set": object.__setattr__, **defaults}
    exec(f"def __init__(self, {', '.join(names)}):\n" + "\n".join(body), namespace)
    init = namespace["__init__"]
    init.__qualname__ = f"{kind.__qualname__}.__init__"
    return init


class _ResultRecord:
    """Share cold value operations instead of compiling them for every record."""

    __slots__ = ()

    def __init__(self, *args, **kwargs):
        # Each record class gets its real constructor when first used, so
        # importing this module generates no code for the classes a run skips.
        kind = next(c for c in type(self).__mro__ if "__dataclass_fields__" in vars(c))
        kind.__init__ = _compile_init(kind)
        kind.__init__(self, *args, **kwargs)

    def __setattr__(self, name, value):
        # Frozen dataclasses reject every edit on the declared record, and
        # field edits on subclasses; a subclass may add its own attributes.
        if "__dataclass_fields__" in vars(type(self)) or name in _record_fields(
            type(self)
        ):
            raise FrozenInstanceError(f"cannot assign to field {name!r}")
        object.__setattr__(self, name, value)

    def __delattr__(self, name):
        if "__dataclass_fields__" in vars(type(self)) or name in _record_fields(
            type(self)
        ):
            raise FrozenInstanceError(f"cannot delete field {name!r}")
        object.__delattr__(self, name)

    def __eq__(self, other):
        if self is other:
            return True
        if type(self) is not type(other):
            return NotImplemented
        return all(
            getattr(self, name) == getattr(other, name)
            for name in _record_fields(type(self), "compare")
        )

    def __hash__(self):
        return hash(
            tuple(getattr(self, name) for name in _record_fields(type(self), "compare"))
        )

    def __repr__(self):
        members = ", ".join(
            f"{name}={getattr(self, name)!r}"
            for name in _record_fields(type(self), "repr")
        )
        return f"{type(self).__qualname__}({members})"


_RecordT = TypeVar("_RecordT")


@dataclass_transform(frozen_default=True, eq_default=False, field_specifiers=(field,))
def _record(cls: type[_RecordT]) -> type[_RecordT]:
    # Fields and constructor signatures are documented separately. Supplying a
    # docstring also avoids dataclasses inspecting all signatures at import.
    if not cls.__doc__:
        cls.__doc__ = f"Immutable {cls.__name__} record."
    # Register standard field/replace/match metadata, without generating any
    # methods. Constructors are built on first use; immutable guards are shared.
    result = dataclass(init=False, eq=False, repr=False)(cls)
    params = vars(result)["__dataclass_params__"]
    params.init = True
    params.frozen = True
    params.eq = False
    return result


# A record field's declaration is also its output schema: its field metadata adds
# JSON Schema keywords to the schema of its type, and states when the field is null
# (``null_when``); the results generator reads both. The type stays plain for users.


@_record
class Endpoints(_ResultRecord):
    """The source and destination node names of a row.

    Pairs and flows retain the given order.
    """

    sources: tuple[str, ...]
    """Source node labels in the given order."""
    destinations: tuple[str, ...]
    """Destination node labels in the given order."""


@_record
class PoolHead(_ResultRecord):
    """The head of a pool, shared by claims on the same placement mesh pair."""

    owner: int
    """First row using the placement pool, or position of an independent capacity pair."""


@_record
class PoolMetadata(_ResultRecord):
    """A row's pool head and the physical sources attached to it."""

    head: PoolHead
    physical_sources: tuple[str, ...]
    _tail: int | None = field(default=None, repr=False)
    synthetic_ingress_cost: ClassVar[Literal[1]] = 1


@_record
class DiscardedShare(_ResultRecord):
    """A branch that received units but did not resolve to a flow."""

    branch: tuple[int, ...]
    units: int
    reason: str


@_record
class ExpansionAccounting(_ResultRecord):
    """Whole units declared, resolved and discarded for one demand."""

    demand: str
    declared: int
    resolved: int
    discarded: int
    discards: tuple[DiscardedShare, ...]


@_record
class ResolvedDemand(_ResultRecord):
    """One demand bound to the prepared graph: its identity, endpoints, priority, units
    at scale 1 and native configuration.
    """

    id: str
    base_id: str
    endpoints: Endpoints
    priority: int
    order: int
    nominal_units: int
    config: ngc.FlowPolicyConfig
    pool: PoolMetadata | None
    _native_endpoints: tuple[tuple[int, ...], tuple[int, ...]]
    # The YAML declaration that labels this demand's refusals, if any.
    yaml_label: str | None = None
    _barred_nodes: tuple[int, ...] = ()
    _excluded: tuple[tuple[int, ...], tuple[int, ...]] = ((), ())

    @property
    def _restrictions(self) -> tuple[tuple[int, ...], tuple[int, ...]]:
        nodes, edges = self._excluded
        return (*self._barred_nodes, *nodes), edges


@_record
class MemberWeight(_ResultRecord):
    """One member of a programmed router and its integer weight (0 included)."""

    edge: DirectedLink
    """The member: a directed link leaving the router."""
    weight: int
    """Its integer weight (0 included)."""


@_record
class ProgrammedRouter(_ResultRecord):
    """A programmed router and the weights for its outgoing directions."""

    router: str
    """The programmed router."""
    members: tuple[MemberWeight, ...]
    """Its members with their integer weights."""


@_record
class SourceWeight(_ResultRecord):
    """A source's share of declared physical volumes toward the destination and its weight."""

    source: str
    """The source node."""
    nominal_physical: Fraction
    """Its share of declared physical volumes toward the destination (a fraction, before scale)."""
    weight: int
    """Its integer source weight."""


@_record
class TableReport(_ResultRecord):
    """The WCMP controller's table toward one destination, by name.

    ``programmed`` lists the routers the controller programs; any other router
    splits equally over its members (ECMP).
    """

    destination: str
    """The destination of the table."""
    programmed: tuple[ProgrammedRouter, ...]
    """The routers the controller programs, with their member weights."""
    source_weights: tuple[SourceWeight, ...] | None = field(
        metadata={"null_when": "the scope is not all_routers"}
    )
    """all_routers: each source's share of declared physical volumes and its weight."""


def approximations(demands: Roster) -> tuple[WeightApproximation, ...]:
    """The weight approximations of a demand set's controller tables."""
    return tuple(
        entry
        for _, table in demands._destination_tables
        for entry in table.approximations
    )


@_record
class Leaf(_ResultRecord):
    """One resolved flow, with its exact share and the whole units at scale one."""

    demand: str
    branch: tuple[int, ...]
    flow: Flow
    priority: int
    rate: Fraction
    units: int
    forwarding: ForwardingModel | Mesh


@_record
class Roster(_ResultRecord):
    """Resolved demands; a set the WCMP controller programs also holds its tables.

    ``controller_tables`` reports the controller's programmed weights, or
    is None when no controller programs the roster.
    """

    name: str
    _demands: tuple[ResolvedDemand, ...]
    accounting: tuple[ExpansionAccounting, ...]
    _expansion_template: tuple[ExpansionParent, ...]
    _destination_tables: tuple[tuple[str, DestinationTable], ...] = ()
    controller_tables: tuple[TableReport, ...] | None = None
    _graph_uid: int | None = None
    _plans: tuple[_Expansion, ...] = field(default=(), compare=False, repr=False)

    _setup: ControllerSetup | None = field(default=None, compare=False, repr=False)
    _topology: _Topology | None = field(default=None, compare=False, repr=False)

    _leaf_reader: Callable[[Roster], tuple[Leaf, ...]] | None = field(
        default=None, compare=False, repr=False
    )

    @cached_property
    def leaves(self) -> tuple[Leaf, ...]:
        """The roster's flows, with exact rates and whole units at scale one."""
        return () if self._leaf_reader is None else self._leaf_reader(self)


@_record
class FailureCase(_ResultRecord):
    """The input and identity of one explicit case."""

    id: str
    kind: Literal["baseline", "failure"]
    pattern: Case


@_record
class PreparationScope(_ResultRecord):
    """The planned queries and bound rosters included in the unit report."""

    queries: tuple[int, ...]
    rosters: tuple[str, ...]


@_record
class InputConstraint(_ResultRecord):
    """The rounding bound for a positive input at the requested precision."""

    kind: ClassVar[Literal["input"]] = "input"
    """The record kind, a fixed tag."""
    path: InputPath
    """Where the input value is declared."""
    amount: Fraction
    """The exact positive physical amount of the input."""
    q_upper_bound: Fraction
    """The largest q at which rounding this input is guaranteed within the precision: precision times the input."""
    met: bool
    """Whether the chosen q meets it."""


@_record
class RangeConstraint(_ResultRecord):
    """A range limit: a value in units against its exclusive limit 2^62 at the tested q."""

    kind: Literal["capacity_sum", "cost_sum", "amount"]
    """What is bounded: a capacity sum, a cost sum, or one amount."""
    path: InputPath | None
    """Where the limiting value is declared, if one input fixes it."""
    tested_q: Fraction
    """The q tested."""
    units_value: int
    """The value at that q (integer units of q)."""
    exclusive_limit: int
    """The exclusive native limit (2^62)."""
    met: bool
    """Whether the value is below the limit."""


@_record
class WeightApproximation(_ResultRecord):
    """Controller weights apportioned because their exact values reached 2^62."""

    kind: ClassVar[Literal["weight_approximation"]] = "weight_approximation"
    path: InputPath
    """The controller roster, destination and router or source with the largest error."""
    max_relative_error: Fraction
    """Largest relative error of the normalized positive shares."""


@_record
class SplitCountConstraint(_ResultRecord):
    """The prepared split-count bound, not a certificate for arbitrary answers."""

    kind: ClassVar[Literal["split_count"]] = "split_count"
    """The record kind, a fixed tag."""
    path: InputPath
    """The first smallest positive link capacity in link insertion order."""
    capacity: Fraction
    """The exact smallest positive physical link capacity, including excluded links."""
    nodes: int
    """The physical network's node count, including excluded nodes."""
    directed_links: int
    """Twice the physical link count, including excluded links and excluding pool attachments."""
    group: InputPath | None = field(metadata={"null_when": "the floor sets the count"})
    """The roster or query that sets the count. The floor wins ties."""
    demands: int
    """Lossless shared equal-split leaves in the winning group, or zero for the floor."""
    tunnels: int
    """Heads times declared tunnels per head in the winning group, or zero for the floor."""
    count: Fraction
    """The maximum of the floor L/4 + 2 and max(k, 1) times that floor plus t over prepared groups."""
    q_upper_bound: Fraction
    """The split-count upper bound on q: precision times the smallest positive capacity divided by the count."""
    met: bool
    """Whether the prepared q meets this bound; the delivery theorem has additional premises."""


@_record
class UnitsReport(_ResultRecord):
    """The prepared unit, its input/count bounds and augmented graph range sums."""

    q: Fraction
    """The bandwidth unit: one unit is q in physical terms."""
    mode: Literal["auto", "manual"]
    """auto (chosen from static bounds) or manual (declared)."""
    precision: Fraction
    """The target input/count budget, greater than zero and at most 0.5."""
    target_met: bool
    """Whether both present input/count bounds hold at q; this does not certify arbitrary analysis answers."""
    input_convention: ClassVar[Literal["offer_up_capacity_down"]] = (
        "offer_up_capacity_down"
    )
    """Available capacity rounds down. Offers, design amounts, and minimum unreserved bandwidth round up."""
    display_convention: ClassVar[Literal["units_authoritative_binary64_display"]] = (
        "units_authoritative_binary64_display"
    )
    """Whole-unit bandwidth results are authoritative. Physical displays derived from these units use binary64."""
    scope: PreparationScope
    """What the preparation covered."""
    limited_by: Literal[
        "input", "split_count", "range", "resolution_floor", "declared", "unbounded"
    ]
    """Which bound selected q; input wins an equal input/split bound."""
    achieved_precision: Fraction | None = field(
        metadata={"null_when": "there is no positive input or capacity"}
    )
    """The maximum of q/v for offers, q/(2*v) for other inputs, and q*count/c_min over present denominators; an input/count budget, not a general answer guarantee."""
    input_bound: InputConstraint | None = field(
        metadata={"null_when": "there is no positive prepared bandwidth input"}
    )
    """The tightest positive input bound, with ties in preparation insertion order."""
    split_bound: SplitCountConstraint | None = field(
        metadata={"null_when": "there is no positive link capacity"}
    )
    """The prepared split-count bound, subject to the documented delivery theorem's premises."""
    range_limit: RangeConstraint | None = field(
        metadata={"null_when": "limited_by is not range"}
    )
    """The range failure at the next finer q when range forced a coarser unit."""
    augmented_capacity_sum_units: int
    """The graph's capacity sum with pool attachments (integer units of q)."""
    augmented_cost_sum: int
    """The graph's cost sum with pool attachments."""
    weight_approximations: tuple[WeightApproximation, ...] = ()
    """Controller weights apportioned because they reached 2^62."""

    def with_approximations(
        self, entries: tuple[WeightApproximation, ...]
    ) -> UnitsReport:
        """This report with the controller's weight approximations, each once.

        They change neither ``target_met`` nor the input/count bounds.
        """
        known = {entry.path for entry in self.weight_approximations}
        new = tuple(entry for entry in entries if entry.path not in known)
        if not new:
            return self
        return replace(self, weight_approximations=(*self.weight_approximations, *new))


@_record
class OutputSelection(_ResultRecord):
    """The optional outputs an analysis was asked for: native flags, cost reports and
    details.
    """

    native: ngc.OutputOptions
    """The user's native output flags; internal report requests are not echoed."""
    cost_distribution: bool
    """Whether cost reports are exported."""
    details: bool = False
    """Whether native per-source, per-tunnel, plan and call fields are exported."""


@_record
class AnalysisMetadata(_ResultRecord):
    """How many workers an analysis used."""

    workers: int


CostReport: TypeAlias = DeliveredByPathCost | MarginalCurve
"""A cost report: delivered units per path cost, or a marginal cost curve."""

CostUnavailableReason: TypeAlias = Literal["mixed_cost_dag", "unsupported_model"]
"""Why a requested capacity cost report is unavailable:
``mixed_cost_dag`` (a pinned DAG whose routes differ in cost) or
``unsupported_model`` (the model's delivery cannot be attributed to path costs).
"""


@_record
class _CapacityRow(_ResultRecord):
    """One capacity answer between a source and a destination group: its native result
    and optional reports.
    """

    id: str
    endpoints: Endpoints
    result: ngc.PlacementResult
    pool: PoolMetadata | None
    cost_distribution: CostReport | None
    unavailable_outputs: Mapping[Literal["cost_distribution"], CostUnavailableReason]
    _topology: _Topology | None = field(default=None, compare=False, repr=False)
    _first_hops: FirstHops | None = field(default=None, compare=False, repr=False)
    _mesh_install: MeshInstall | None = field(default=None, compare=False, repr=False)
    _mesh_plan: TunnelPlan | None = field(default=None, compare=False, repr=False)
    _allowed: NDArray[np.bool_] | None = field(default=None, compare=False, repr=False)


@_record
class _SelfPair(_ResultRecord):
    """A node paired with itself in a capacity question; its capacity is 0."""

    kind: ClassVar[Literal["self"]] = "self"
    """The record kind, a fixed tag."""
    id: str
    """The row's stable identifier within its analysis."""
    node: str
    """The node that is both source and target."""
    capacity_units: ClassVar[Literal[0]] = 0
    """Always 0: a node's capacity to itself is not a question."""


RowT = TypeVar("RowT")


class Termination(IntEnum):
    """Outcome of one row in a flow analysis.

    Read the code as `Termination(int(analysis.termination[case, row]))`.
    `NOT_RUN` marks a row that was never evaluated.
    """

    NOT_RUN = -1
    COMPLETE = 0
    NO_ROUTE = 1
    EXHAUSTED = 2
    NO_ACTIVE_WEIGHT = 3


StateName: TypeAlias = Literal["converged", "stale", "repair"]
# The order in which a case computes and reports its states.
STATE_ORDER: tuple[StateName, ...] = ("converged", "stale", "repair")


@_record
class DeadCap(_ResultRecord):
    """A declared root group with no live member in a case, and its fixed cap.

    Its traffic is dropped at its router; ``group`` is its index in the tree.
    """

    destination: str
    """The destination node name."""
    router: str
    """The router node name."""
    forwarding_group: str
    """The forwarding group (tree) name."""
    group: int
    """The root group's index in the tree."""
    cap: Fraction
    """The group's fixed cap: its share of the router's traffic (a fraction)."""


@_record
class CaseState(_ResultRecord, Generic[RowT]):
    """One state of a case: its rows and totals, or its forwarding failure.

    ``dead_caps`` lists the dead root groups of a group-scope demand set in the
    converged and repair states; it is None elsewhere.
    """

    rows: tuple[RowT, ...]
    totals: PlacementTotals | None
    failure: ForwardingFailure | None = None
    dead_caps: tuple[DeadCap, ...] | None = None


@_record
class CaseResult(_ResultRecord, Generic[RowT]):
    """One failure case and its states, by name."""

    case: FailureCase
    states: Mapping[StateName, CaseState[RowT]]


class _PreparedResult(_ResultRecord):
    """An analysis using the preparation's unit and report.

    A later-bound demand set adds its controller weight approximations.
    """

    __slots__ = ()
    prepared: Prepared

    @property
    def _topology(self) -> _Topology:
        return self.prepared._topology

    @property
    def units_report(self) -> UnitsReport:
        report = self.prepared.units_report
        # A demand set bound after preparation brings its own approximations.
        demands = getattr(getattr(self, "query", None), "demands", None)
        if demands is None:
            return report
        return report.with_approximations(
            approximations(self.prepared.rosters[demands])
        )


@_record
class _CapacityCapture(_PreparedResult):
    """The answer of ``capacity``: the question asked and one result per failure case."""

    kind: ClassVar[Literal["capacity"]] = "capacity"
    prepared: Prepared
    metadata: AnalysisMetadata
    outputs: OutputSelection
    cases: tuple[CaseResult[_CapacityRow | _SelfPair], ...]
    query: CapacityQuery


_ScaleStop = Literal["resolution", "up_to", "offer_range", "unbounded"]
_ScaleOutcome = Literal["feasible", "infeasible", "range", "failed"]


@_record
class RangeRefusal(_ResultRecord):
    """The amount or graph capacity sum that exceeded the units domain."""

    path: InputPath
    reason: Literal["amount", "capacity_sum"]
    message: str
    value: Fraction
    q: Fraction
    units: int


@_record
class MaxScaleProbe(_ResultRecord):
    """One exact trial scale and its totals, range refusal or placement failure."""

    index: int
    scale: Fraction
    outcome: _ScaleOutcome
    totals: PlacementTotals | None
    range_refusal: RangeRefusal | None
    failure: ForwardingFailure | None


@_record
class MaxScaleAnalysis(_ResultRecord):
    """A search on one case, reporting the greatest fitting factor on the declared grid."""

    scale: Fraction | None
    """The established finite maximum, if any."""
    best_probe: int | None
    """The best feasible probe's index in history, if any."""
    stop_reason: _ScaleStop | None
    history: tuple[MaxScaleProbe, ...]
    best: PlacementAnalysis | None
    """The best probe's placement, if any."""
    probes: Mapping[int, PlacementAnalysis] | None
    """In-range, completed placements by history index when requested."""
    failure: ForwardingFailure | None
    """The reason the maximum could not be established for this case."""
    bound: Fraction | None
    """The solver's capacity bound when the proof uses it."""


@_record
class ExpansionLeaf(_ResultRecord):
    """A leaf of a demand's expansion tree: one resolved demand, or a discarded share
    with its reason.
    """

    id: str
    order: int
    endpoints: Endpoints | None
    discard_reason: str | None
    """The reason supplied by the demand tree, or None for a resolved leaf.
    A model's demand expansion uses ``self_pair``, ``filtered`` and ``empty_selection``.
    If every branch is excluded, the first exclusion in canonical group and node
    order supplies the reason.
    """
    _pooled: bool = field(default=False, repr=False, compare=False)


@_record
class ExpansionSplit(_ResultRecord):
    """A node of a demand's expansion tree whose units split over its children."""

    label: str
    children: tuple[ExpansionSplit | ExpansionLeaf, ...]


@_record
class ExpansionParent(_ResultRecord):
    """One declared demand: its declaration and its expansion tree.

    ``config`` is the native configuration of its first resolved leaf (None
    when every leaf of a named pinned declaration was discarded).
    """

    priority: int
    policy: DemandPolicy
    config: ngc.FlowPolicyConfig | None
    base_id: str
    declaration_ordinal: int
    physical_volume: Number
    root: ExpansionSplit | ExpansionLeaf
