"""Native call outputs and physical snapshot readings."""

from typing import Any, cast

import netgraph_core as ngc
import numpy as np

from ngraph.model._typed_network import DirectedLink


def required_outputs(
    selected: ngc.OutputOptions,
    *,
    by_source: bool = False,
    program: bool = False,
    residual: bool = False,
) -> ngc.OutputOptions:
    """Keep every user flag and add only required completed-result fields."""
    if (
        (not by_source or selected.by_source)
        and (not program or selected.program)
        and (not residual or selected.residual)
    ):
        return selected
    return ngc.OutputOptions(
        edge_flows=selected.edge_flows,
        residual=selected.residual or residual,
        edge_reservations=selected.edge_reservations,
        saturated_boundary_edges=selected.saturated_boundary_edges,
        min_cut=selected.min_cut,
        by_source=selected.by_source or by_source,
        program=selected.program or program,
    )


class _PhysicalPlan:
    """A tunnel plan's cost omits the private hops of each built tunnel."""

    def __init__(self, native, private_hops):
        self._native = native
        self._private_hops = private_hops

    @property
    def total_tunnel_cost(self):
        plan = self._native
        cost = plan.total_tunnel_cost
        if (
            cost is not None
            and plan.max_bandwidth_per_tunnel
            and plan.heads_with_capacity
        ):
            cost -= (
                self._private_hops
                * plan.tunnels_per_head
                * len(plan.heads_with_capacity)
            )
        return cost

    def __getattr__(self, name):
        return getattr(self._native, name)

    def __dir__(self):
        return sorted(set(super().__dir__()) | set(dir(self._native)))


class _PhysicalResult:
    """Read physical residual and boundary fields from a native result."""

    __slots__ = (
        "_native",
        "_physical",
        "_publish_residual",
        "saturated_boundary_edges",
        "_pool",
        "_terminal_cost",
        "_min_cut",
        "_coordinates",
        "_down",
    )

    def __init__(
        self,
        native,
        physical,
        residual,
        boundary,
        pool,
        terminal_cost,
        min_cut,
        coordinates=None,
        down=None,
    ):
        self._native = native
        self._physical = physical
        self._publish_residual = residual
        self.saturated_boundary_edges = boundary
        self._pool = pool
        self._terminal_cost = terminal_cost
        self._min_cut = min_cut
        self._coordinates = coordinates
        self._down = down

    @property
    def residual(self):
        if not self._publish_residual:
            return None
        values = self._native.residual
        values[self._physical] = 0
        if self._coordinates is not None:
            values = values[self._coordinates[0]]
        if self._down is not None:
            values[self._down] = 0
        return values

    @property
    def plan(self):
        native = self._native.plan
        private_hops = int(self._pool) + int(self._terminal_cost)
        return (
            _PhysicalPlan(native, private_hops)
            if private_hops and native is not None
            else native
        )

    @property
    def min_cut(self):
        return None if self._min_cut is None else list(self._min_cut)

    @property
    def total_cost(self):
        cost = self._native.total_cost
        if cost is not None and self._terminal_cost:
            return cost - self._native.delivered
        return cost

    def __getattr__(self, name: str) -> Any:
        if name in self.__slots__:
            raise AttributeError(name)
        value = getattr(self._native, name)
        if self._coordinates is not None and value is not None:
            order, indices = self._coordinates
            if name in {"edge_flows", "edge_reservations"}:
                return value[order]
            if name in {"edge_drops", "call_edge_drops"}:
                return sorted(
                    (indices[edge], units) for edge, units in value if edge in indices
                )
        return value

    def __copy__(self):
        boundary = self.saturated_boundary_edges
        return _PhysicalResult(
            self._native,
            self._physical,
            self._publish_residual,
            None if boundary is None else boundary.copy(),
            self._pool,
            self._terminal_cost,
            self._min_cut,
            self._coordinates,
            self._down,
        )

    def _masked(self, down):
        return _PhysicalResult(
            self._native,
            self._physical,
            self._publish_residual,
            self.saturated_boundary_edges,
            self._pool,
            self._terminal_cost,
            self._min_cut,
            self._coordinates,
            down,
        )

    def __dir__(self):
        return sorted(set(super().__dir__()) | set(dir(self._native)))


def physical_result(
    topology,
    result,
    mask,
    sources,
    selected,
    ledger=None,
    *,
    pooled=False,
    terminal_cost=False,
    coordinates=None,
):
    """Report the physical boundary on the delivery case at this row's snapshot."""
    private = bool(topology.pool_heads or topology._egress_edges)
    if (
        not pooled
        and not terminal_cost
        and coordinates is None
        and not selected.saturated_boundary_edges
        and not (private and (selected.residual or selected.min_cut))
    ):
        return result

    boundary = None
    if selected.saturated_boundary_edges:
        boundary = []
        allowed = mask.node_allowed()
        live = [source for source in sources if allowed[source]]
        if live:
            if ledger is None:
                # The independent evaluator returns the snapshot, not its ledger.
                ledger = ngc.FlowLedger(topology.graph)
                ledger.reset(result.residual)
            if private:
                mask = ngc.Eligibility.intersect(
                    mask,
                    topology.graph.eligibility(excluded_edges=topology._private_edges),
                )
            boundary = ledger.saturated_boundary_edges(live, mask)

    private_edges = np.asarray(topology._private_edges, dtype=np.intp)
    cut = result.min_cut
    if cut is not None:
        cut = [
            edge for edge in cut if isinstance(topology.edge_refs[edge], DirectedLink)
        ]
    if coordinates is not None:
        _, indices = coordinates
        if cut is not None:
            cut = sorted(indices[edge] for edge in cut)
        if boundary is not None:
            boundary = sorted(indices[edge] for edge in boundary)
    return cast(
        ngc.PlacementResult,
        _PhysicalResult(
            result,
            private_edges,
            selected.residual,
            boundary,
            pooled,
            terminal_cost,
            cut,
            coordinates,
        ),
    )
