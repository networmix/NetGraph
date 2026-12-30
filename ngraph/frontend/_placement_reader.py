"""Map the module's placement request to source installations and deliveries."""

from collections import defaultdict
from dataclasses import dataclass, replace
from fractions import Fraction
from itertools import chain

import netgraph_core as ngc
import numpy as np
from netlab_model import (
    CaseEvidence,
    CaseOutputs,
    DelayRefusal,
    DenseOutput,
    Fullest,
    InstalledBefore,
    MinCut,
    Model,
    OutputRow,
    OutputUnavailable,
    PairPlan,
    PlacementRows,
    Request,
    Result,
    ResultStudy,
    TunnelFlow,
    TunnelHead,
    TunnelPlan,
    TunnelSource,
    address_order,
    case_capacities,
)

from ngraph._errors import (
    InputError,
    _MissingWeightRefusal,
    _PlacementCostRefusal,
    _PlacementDelayRefusal,
    _SubQuantumCapacityError,
)
from ngraph.analysis.cases import Case, Elements
from ngraph.analysis.delays import (
    _INSTALLED_DELAY_REASON,
    _DelayGroups,
    _DelayRefusal,
    _GroupReading,
)
from ngraph.analysis.demands import _leaf_expansions
from ngraph.analysis.flow_results import Unavailable
from ngraph.analysis.placement import _CaseOffers, _excused_leaves, _forecast, _place
from ngraph.analysis.units import _check_capacity_quantum, capacity_units
from ngraph.frontend._capacity_refusal import (
    case_location,
    case_refusal,
    reduced_capacity_refusal,
)
from ngraph.frontend._evidence import placement_evidence
from ngraph.frontend._outputs import _Edges
from ngraph.model._typed_network import DirectedLink, SyntheticIngress, _read_only
from ngraph.model.demand import Mesh
from ngraph.results import Termination

_NAMES = ("offered", "delivered", "lost_capacity", "lost_path", "excused")
_PLACEMENT_CHUNK = 128
_BASE_CASE = Case()


def _batch_error(error: InputError, study: int, start: int, end: int) -> None:
    """Move a solver's case position into the enclosing Model study."""
    if error._case_position is not None:
        error._case_position = study, start + error._case_position[1]
    elif (
        len(error.path) >= 2
        and error.path[0] == "cases"
        and isinstance(error.path[1], int)
    ):
        error._case_position = study, start + error.path[1]
    elif end == start + 1:
        error._case_position = study, start


@dataclass(frozen=True)
class BgpCase(Case):
    """A case in which BGP reads more than a placement: a drain, or links that drop silently."""

    state: int = 0
    drops: tuple[DirectedLink, ...] = ()


def _located(nodes, wires):
    """Read Model rows of nodes, links and directions as positions in the network."""

    def node_ids(values):
        return tuple(sorted({nodes[row] for row in values if row in nodes}))

    def wire_ids(values):
        return tuple(sorted({wires[row] for row in values if row in wires}))

    def directions(values):
        return tuple(
            DirectedLink(wires[wire], nodes[sender])
            for wire, sender in values
            if wire in wires
        )

    return node_ids, wire_ids, directions


def state_case(state, nodes, wires, reference: Case = _BASE_CASE) -> Case:
    """What a maintenance state does to the network before any failure."""
    node_ids, wire_ids, directions = _located(nodes, wires)
    return Case(
        nodes=tuple(sorted(set(reference.nodes).union(node_ids(state.exclude.nodes)))),
        links=tuple(sorted(set(reference.links).union(wire_ids(state.exclude.links)))),
        edges=(*reference.edges, *directions(state.exclude.edges)),
        metrics={
            DirectedLink(wires[wire], nodes[sender]): metric
            for wire, sender, metric in state.metric
            if wire in wires
        },
        last_resort=Elements(
            nodes=node_ids(state.last_resort.nodes),
            links=wire_ids(state.last_resort.links),
            edges=directions(state.last_resort.edges),
        ),
        prefix_metrics={
            nodes[row]: metric for row, metric in state.prefix_metric if row in nodes
        },
    )


def _conditions(request, bound, study_index, study, *, reference: Case = _BASE_CASE):
    """Report the plan, delivery and excusable failure nodes for every case."""
    topology = bound._topology
    network = bound.network
    nodes, wires = _Edges(bound, request).case_rows
    failures = study.cases
    state = request.states[study.state]

    def rows(relation, case):
        return tuple(map(int, relation.targets_at(case)))

    node_ids, wire_ids, directions = _located(nodes, wires)
    base = state_case(state, nodes, wires, reference)
    for case in range(len(failures.causes)):
        down = node_ids(rows(failures.nodes, case))
        caps = {}
        circuits = failures.circuits[case]
        for wire, pair in case_capacities(
            request.model, request.network, circuits
        ).items():
            link = wires[wire]
            for side, capacity in enumerate(pair):
                try:
                    _check_capacity_quantum(
                        capacity, bound.q, ("network", "link_capacity", link, side)
                    )
                except _SubQuantumCapacityError as error:
                    refusal = reduced_capacity_refusal(
                        request,
                        error,
                        link,
                        side,
                        circuits,
                        failures.causes[case],
                        range_limited=bound.units_report.limited_by == "range",
                    )
                    raise case_refusal(request, study_index, case, refusal) from error
            a, b = pair
            caps[DirectedLink(link, int(network.link_source[link]))] = a
            caps[DirectedLink(link, int(network.link_target[link]))] = b
        plan = Case(
            nodes=tuple(sorted(set(base.nodes) | set(down))),
            links=tuple(
                sorted(set(base.links) | set(wire_ids(rows(failures.links, case))))
            ),
            edges=(
                *base.edges,
                *directions(failures.edges[case] if failures.edges else ()),
            ),
            capacities=caps,
            metrics=base.metrics,
            last_resort=base.last_resort,
            prefix_metrics=base.prefix_metrics,
        )
        drop_nodes = set(node_ids(rows(failures.drop_nodes, case)))
        drops = set(
            directions(failures.drop_edges[case] if failures.drop_edges else ())
        )
        drop_links = set(wire_ids(rows(failures.drop_links, case)))
        if drop_nodes or drop_links:
            for i, (a, b) in enumerate(
                zip(network.link_source, network.link_target, strict=True)
            ):
                if i in drop_links or a in drop_nodes or b in drop_nodes:
                    drops.update((DirectedLink(i, int(a)), DirectedLink(i, int(b))))
        deliver = _delivery_case(topology, plan, drops, drop_nodes)
        if request.bgp is not None:
            # BGP loses traffic at the links. A router that drops without any has none to lose.
            deliver.dropped = False
            if (
                state.as_path_prepend
                or state.link_as_path_prepend
                or state.prefix_metric
                or drops
            ):
                plan = BgpCase(**vars(plan), state=study.state, drops=tuple(drops))
        # Installed-before runs replace the plan with the plan state's base.
        yield (
            (base if isinstance(request.forwarding, InstalledBefore) else plan),
            deliver,
            frozenset(down),
        )


class _Delivery:
    def __init__(self, case, dropped):
        self.case = case
        self.dropped = dropped


def _delivery_case(topology, plan, drops, drop_nodes):
    directed = {}
    for key, amount in plan.capacities.items():
        if isinstance(key, DirectedLink):
            directed[key] = amount
        else:
            directed[DirectedLink(key, int(topology._link_source[key]))] = amount
            directed[DirectedLink(key, int(topology._link_target[key]))] = amount
    directed.update(dict.fromkeys(drops, 0))
    return _Delivery(
        Case(plan.nodes, plan.links, plan.edges, directed),
        bool(drops or drop_nodes),
    )


def _capacity_grid(bound, case):
    network = bound.network
    # The prepared quantum is a power of two and exact in binary64.
    quantum = float(bound.q)
    base = bound._topology._base_directional_units
    if not (case.capacities or case.edges or case.links or case.nodes):
        return base
    values = base.copy()
    for key, amount in case.capacities.items():
        if isinstance(key, DirectedLink):
            side = bound._topology._link_side(key)
            values[key.link, side] = capacity_units(
                amount, quantum, ("cases", "capacities", key.link)
            )
        else:
            values[key] = capacity_units(amount, quantum, ("cases", "capacities", key))
    for edge in case.edges:
        values[edge.link, bound._topology._link_side(edge)] = 0
    values[list(case.links)] = 0
    if case.nodes:
        closed = tuple(case.nodes)
        ends = network.link_source, network.link_target
        values[np.isin(ends[0], closed) | np.isin(ends[1], closed)] = 0
    return values


def load_rank(model: Model, item: Fullest):
    """Order the most loaded direction first; an equal load goes by address."""
    wire, sender = item.edge
    return (
        -Fraction(item.load, item.capacity),
        address_order(model.links.addresses[wire]),
        address_order(model.nodes.addresses[sender]),
    )


class _FullestReader:
    """Find the direction that a case fills most, of all directions with capacity."""

    def __init__(self, request, bound):
        nodes, names = _Edges(bound, request).nodes, bound.network.node_names
        ends = bound.network.link_source, bound.network.link_target
        links, senders = request.model.links.addresses, request.model.nodes.addresses
        self.edges = [
            (int(wire), nodes[names[end[link]]])
            for link, wire in enumerate(request.network.link_rows)
            for end in ends
        ]
        # An equal share goes by address.
        orders = [
            (address_order(links[wire]), address_order(senders[sender]))
            for wire, sender in self.edges
        ]
        places = {order: i for i, order in enumerate(sorted(set(orders)))}
        self.order = np.array([places[order] for order in orders], dtype=np.int64)

    def find(self, capacities, loads):
        units, carried = capacities.reshape(-1), loads.reshape(-1)
        able = units.nonzero()[0]
        if not len(able):
            return None
        shares = carried[able] / units[able]
        most = shares.max()
        # Floats choose the few that can be the fullest, and exact shares decide.
        near = able[shares >= most * (1 - 1e-9)]
        if most:
            exact = [Fraction(int(carried[i]), int(units[i])) for i in near]
            greatest = max(exact)
            near = near[[share == greatest for share in exact]]
        found = near[self.order[near].argmin()]
        load, capacity = int(carried[found]), int(units[found])
        return Fullest(self.edges[found], load, capacity, len(near) - 1)


def _placement_options(request, outputs):
    return replace(
        outputs,
        drops_by_edge=True,
        # The fullest direction of each case needs them.
        loads=True,
    )


def _projection(request, bound, query, outputs, workers):
    options = _placement_options(request, outputs)
    if request.delay_bounds:
        groups = _DelayGroups(
            request.demand_names,
            tuple((group.limit, group.positions) for group in request.delay_bounds),
        )
    else:
        groups = None
    # Cases of drawn demand and paths laid for a forecast share their graphs.
    drawn = bool(request.demands.drawn_scales)
    shared = (
        _CaseOffers(bound, query)
        if drawn or _forecast(bound.rosters[query.demands])
        else None
    )

    def place(study_index, start, end, outputs, delay_groups=None):
        return _place(
            bound,
            query,
            tuple(item[0] for item in cases[start:end]),
            outputs,
            workers,
            delay_groups=delay_groups,
            offers=tuple(
                request.case_amounts(study_index, i) for i in range(start, end)
            )
            if drawn
            else None,
            case_offers=shared,
            case_label=lambda position: case_location(
                request, study_index, start + position
            ),
        )

    seen = {}
    first = native = None
    healthy = Case()
    before = isinstance(request.forwarding, InstalledBefore)
    delivery_options = replace(options, forwarding=False)

    def batches(study_index, study, cases):
        nonlocal first, native
        chunk = _PLACEMENT_CHUNK
        if any(study.cases.circuits):
            chunk = 16
        elif drawn:
            # The threads wait for the slowest case of a batch, and draws of demand
            # differ much in the time they take.
            chunk = len(cases)
        i = 0
        while i < len(cases):
            plan, delivery, _ = cases[i]
            # The healthy network with the mean demand is also the native result.
            nominal = plan == healthy and not (drawn and i)
            if before or delivery.dropped:
                # A draw admits its own offer, so it shares no installation.
                if drawn or plan not in seen:
                    try:
                        seen[plan] = place(
                            study_index,
                            i,
                            i + 1,
                            # The requested reading is on delivery, not installation.
                            replace(options, forwarding=True, delay_distribution=False),
                        )
                    except (_MissingWeightRefusal, _PlacementCostRefusal) as error:
                        raise error.located(offset=i, study=study_index) from error
                    except InputError as error:
                        _batch_error(error, study_index, i, i + 1)
                        raise
                source = seen[plan]
                f = source.outputs.forwarding[0]
                j = i + 1
                while (
                    not drawn
                    and j < len(cases)
                    and j - i < chunk
                    and cases[j][0] == plan
                    and (before or cases[j][1].dropped)
                ):
                    j += 1
                if isinstance(f, Unavailable):
                    # A failed source supplies no injection to any of these cases.
                    result = None
                else:
                    try:
                        result = f._run(
                            cases=tuple(item[1].case for item in cases[i:j]),
                            outputs=delivery_options,
                            workers=workers,
                        )
                    except _PlacementDelayRefusal as error:
                        raise error.located(offset=i, study=study_index) from error
                    except InputError as error:
                        _batch_error(error, study_index, i, j)
                        raise
                if first is None:
                    first = source
                if (
                    native is None
                    and nominal
                    and not options.delay_distribution
                    and not request.delay_bounds
                ):
                    native = source
                yield i, j, result, source
            else:
                j = i + 1
                # Isolate a healthy case so it can also be the native result.
                while (
                    not nominal
                    and j < len(cases)
                    and j - i < chunk
                    and (drawn or cases[j][0] != healthy)
                    and not cases[j][1].dropped
                ):
                    j += 1
                result = native if nominal else None
                if result is None:
                    try:
                        result = place(study_index, i, j, options, groups)
                    except (
                        _MissingWeightRefusal,
                        _PlacementCostRefusal,
                        _PlacementDelayRefusal,
                    ) as error:
                        raise error.located(offset=i, study=study_index) from error
                    except InputError as error:
                        _batch_error(error, study_index, i, j)
                        raise
                if first is None:
                    first = result
                if native is None and nominal:
                    native = result
                yield i, j, result, None
            i = j

    for study_index, study in enumerate(request.studies):
        cases = tuple(_conditions(request, bound, study_index, study))
        pending = batches(study_index, study, cases)
        head = next(pending)
        yield study, cases, chain((head,), pending), first


def _scope_key(forwarding):
    return ("mesh" if isinstance(forwarding, Mesh) else "domain", forwarding.name)


def _positions(request, rows):
    addresses = request.demand_names
    positions = {address: i for i, address in enumerate(addresses)}
    return tuple(
        (positions[row.demand], expansion)
        for row, expansion in zip(rows, _leaf_expansions(rows), strict=True)
    )


def _accounting(request, accounting):
    addresses = request.demand_names
    reasons = {
        account.demand: account.discards[0].reason
        for account in accounting
        if account.discards
    }
    declared = tuple(
        rate * scale * request.scale
        for rate, scale in zip(
            request.demands.rate.values(), request.demands.scale, strict=True
        )
    )
    discard_reasons = tuple(reasons.get(address) for address in addresses)
    discarded = tuple(
        rate if reason else 0
        for rate, reason in zip(declared, discard_reasons, strict=True)
    )
    resolved = tuple(
        rate - lost for rate, lost in zip(declared, discarded, strict=True)
    )
    return declared, resolved, discarded, discard_reasons


def _reading_values(bound, request, native, case_count, positions, first, *, drops):
    """Yield optional case readings in module coordinates."""
    edge_map = _Edges(bound, request)
    nodes, _ = edge_map.case_rows
    by_index = {i: row for row, i in nodes.items()}
    pool_sources = defaultdict(dict)
    for ingress in native.ingress:
        pool_sources[ingress.owner][by_index[ingress.source]] = None

    def head(value):
        return (
            TunnelHead(node=by_index[value])
            if isinstance(value, int)
            else TunnelHead(sources=tuple(pool_sources[value.owner]))
        )

    edge = edge_map.edge

    def source(row):
        return TunnelSource(
            head(row.source),
            row.offered,
            row.admitted,
            row.delivered,
            row.source_drops,
            row.edge_drops,
        )

    def plan(row):
        return TunnelPlan(
            row.design_demand,
            tuple(
                PairPlan(
                    head(pair.head),
                    by_index[pair.destination],
                    pair.design_demand,
                    pair.tunnel_count,
                    pair.tunnels_up,
                    pair.bandwidth,
                )
                for pair in row.pairs
            ),
            row.total_reserved_bandwidth,
            row.total_planned_bandwidth,
            row.total_tunnel_cost,
            row.headroom_penalty,
            row.max_lossless_offer,
        )

    convert = {
        "min_cut": lambda value: MinCut(tuple(map(edge, value))),
        "saturated_boundary_edges": lambda value: tuple(map(edge, value)),
        "plan": plan,
        "drops_by_edge": lambda value: tuple(
            (edge(item.edge), item.units) for item in value
        ),
        "by_source": lambda value: tuple(map(source, value)),
        "by_tunnel": lambda value: tuple(
            TunnelFlow(
                item.entry_id,
                head(item.head),
                item.status,
                item.assigned,
                item.delivered,
                item.total_edge_drops,
            )
            for item in value
        ),
    }
    for name in (*convert, "cost_distribution", "delay_distribution"):
        if name == "drops_by_edge" and not drops:
            continue
        projector = convert.get(name)
        grid = getattr(native.outputs, name)
        if grid is None:
            continue
        yield (
            name,
            {
                first + i: tuple(
                    OutputRow(
                        pos[0],
                        pos[1],
                        OutputUnavailable(item.reason)
                        if isinstance(item, Unavailable)
                        else item
                        if projector is None
                        else projector(item),
                    )
                    for pos, item in zip(positions, grid[i], strict=True)
                )
                for i in range(case_count)
                if not native.failed[i]
            },
        )
    for name in ("residual", "edge_reservations"):
        values = getattr(native.outputs, name)
        if values is None:
            continue
        for i in range(case_count):
            if native.failed[i]:
                continue
            if name == "residual" and not positions:
                assert native._case_residual is not None
                links = native._case_residual[i].T
            else:
                links = values.links[i].transpose(0, 2, 1)
            ingress = {}
            if values.ingress is not None:
                for pos, vector in zip(positions, values.ingress[i], strict=True):
                    ingress[pos] = tuple(
                        (edge(ref), int(units))
                        for ref, units in zip(native.ingress, vector, strict=True)
                        if units
                    )
            yield name, {first + i: (links, ingress)}


def _case_outputs(link_rows, case_count, positions, readings, failures):
    dense = {}
    for name in ("residual", "edge_reservations"):
        if not (cells := readings.pop(name, None)):
            continue
        indices = tuple(cells)
        if not positions and name == "residual":
            dense[name] = DenseOutput(
                np.stack([cells[i][0] for i in indices]), indices, link_rows
            )
            continue
        dense[name] = DenseOutput(
            np.stack([cells[i][0] for i in indices]),
            indices,
            link_rows,
            positions,
            ingress={i: cells[i][1] for i in indices},
        )
    return CaseOutputs(case_count, **dense, **readings, failures=failures)


class ScopeLoads:
    """The loads of each case by forwarding scope, link and sending end."""

    def __init__(self, request, case_count):
        self._scopes = request.scope_keys
        self._index = {key: i for i, key in enumerate(self._scopes)}
        links = len(request.network.link_rows)
        self._units = np.zeros((case_count, len(self._scopes), links, 2), np.int64)

    def add(self, case, native, at):
        loads = native.outputs.scope_loads
        assert loads is not None
        for i, scope in enumerate(native.scopes):
            self._units[case, self._index[_scope_key(scope)]] = loads[at, i]

    def fields(self):
        """The fields of `ResultStudy` that hold the loads."""
        return {
            "scope_from_a": _read_only(self._units[..., 0]),
            "scope_from_b": _read_only(self._units[..., 1]),
            "load_scopes": self._scopes,
        }

    def case(self, index):
        return _read_only(self._units[index].copy())


def scale_outputs(request, bound, analyses, outputs, failures):
    best = next((value.best for value in analyses if value.best is not None), None)
    if best is None:
        return CaseOutputs(len(analyses), failures=failures) if failures else None
    positions = _positions(request, best.rows)
    readings = defaultdict(dict)
    for i, value in enumerate(analyses):
        if value.best is not None:
            for name, cells in _reading_values(
                bound, request, value.best, 1, positions, i, drops=outputs.drops_by_edge
            ):
                readings[name].update(cells)
    if not readings and not failures:
        return None
    return _case_outputs(
        tuple(map(int, request.network.link_rows)),
        len(analyses),
        positions,
        readings,
        failures,
    )


def _reference_costs(roster):
    """Least cost on the roster's healthy graph before admitting any traffic."""
    topology = roster._topology
    assert topology is not None
    graph = topology.graph
    costs = []
    for demand in roster._demands:
        sources = tuple(
            topology.node_id_by_name[node] for node in demand.endpoints.sources
        )
        targets = demand._native_endpoints[1]
        mask = topology._routing_mask(topology.disabled, *demand._restrictions)
        # Physical sources never enter the private pool heads. Starting here also
        # keeps the artificial ingress metric out of the reference cost.
        options = ngc.SpfOptions(
            ngc.Direction.FORWARD, targets=targets, eligibility=mask
        )
        costs.append(ngc.spf(graph, sources, options).target_cost)
    return tuple(costs)


def _delay_readings(
    request: Request, row: tuple[_GroupReading, ...], offered
) -> tuple[int | tuple[int, int] | DelayRefusal, ...]:
    percentile = request.delay_percentile
    assert percentile is not None
    readings = []
    for bound, value in zip(request.delay_bounds, row, strict=True):
        if isinstance(value, int):
            readings.append(value)
            continue
        demand, reading = value
        if isinstance(reading, _DelayRefusal):
            readings.append(DelayRefusal(reading.kind, demand, reading.detail))
            continue
        total = sum(int(offered[pos]) for pos in bound.positions)
        lower, upper = reading.lower, reading.upper
        required = percentile * total
        if lower * 100 >= required or upper * 100 < required:
            readings.append((lower, upper))
        else:
            readings.append(
                DelayRefusal(
                    "ambiguous",
                    demand,
                    f"{reading.detail}; proven group count is {lower} to {upper} within {bound.limit}",
                )
            )
    return tuple(readings)


def placement_result(
    request, bound, query, outputs, workers, *, evidence=False, selected=None
):
    edge_map = _Edges(bound, request) if evidence else None
    studies = []
    healthy = None
    replay_delay = _unsupported_delay(request, _INSTALLED_DELAY_REASON)

    offset = 0
    projected = _projection(request, bound, query, outputs, workers)
    for study_index, (study, cases, batches, first) in enumerate(projected):
        assert first is not None
        rows = first.rows
        positions = _positions(request, rows)
        leaf_positions = {
            (leaf.demand, leaf.expansion): i for i, leaf in enumerate(request.leaves)
        }
        scope_positions = [[] for _ in request.scope_keys]
        for demand, scope in enumerate(request.demands.forwarding):
            scope_positions[scope].append(demand)
        link_count = len(request.network.link_rows)
        public = outputs.loads or outputs.edge_flows
        loads = (
            np.zeros((len(cases), link_count, 2), dtype=np.int64) if public else None
        )
        scoped = ScopeLoads(request, len(cases)) if public else None
        leaf_values = np.zeros((5, len(cases), len(request.leaves)), dtype=np.int64)
        totals = np.zeros((5, len(cases), len(request.demands.rows)), dtype=np.int64)
        fullest, delay_within = [], []
        reader = _FullestReader(request, bound)
        failures = {}
        readings = defaultdict(dict)
        case_evidence: list[CaseEvidence | None] | None = None
        control_rows: PlacementRows | None = None
        if evidence:
            case_evidence = [None for _ in cases]
        for start, end, result, source in batches:
            if healthy is None:
                candidate = source if source is not None else result
                if candidate is not None and candidate.cases == (Case(),):
                    healthy = candidate
            for i in range(start, end):
                _, delivery, down = cases[i]
                local = i - start
                excused = _excused_leaves(rows, down)
                placed, at = (source, 0) if result is None else (result, local)
                assert placed is not None
                failure = placed.failures.get(at)
                if failure is not None:
                    failures[i] = replace(failure, in_source=result is None)
                elif case_evidence is not None:
                    assert edge_map is not None and result is not None
                    entry = placement_evidence(
                        edge_map, result, local, outputs, excused, control_rows
                    )
                    case_evidence[i] = entry
                    if i == 0 and isinstance(entry.rows, PlacementRows):
                        control_rows = entry.rows
                case_loads = (
                    None
                    if result is None or result.outputs.loads is None
                    else result.outputs.loads[local]
                )
                if failure is not None:
                    fullest.append(None)
                    if request.delay_bounds:
                        delay_within.append(None)
                    continue
                assert result is not None
                caps = _capacity_grid(bound, delivery.case)
                assert case_loads is not None
                fullest.append(reader.find(caps, case_loads))
                if loads is not None and scoped is not None:
                    loads[i] = case_loads
                    scoped.add(i, result, local)
                for j, (pos, masked) in enumerate(zip(positions, excused, strict=True)):
                    reference = int(result._offered[local, j])
                    if masked:
                        values = 0, 0, 0, 0, reference
                    else:
                        routed = result.outputs.drops_by_edge[local, j]
                        arrived = int(result.delivered[local, j])
                        lost = reference - arrived
                        edge_path = sum(
                            item.units
                            for item in routed
                            if isinstance(item.edge, SyntheticIngress)
                            or not caps[
                                item.edge.link, bound._topology._link_side(item.edge)
                            ]
                        )
                        if rows[j].forwarding.admission == "none":
                            path = edge_path
                            if (
                                rows[j].forwarding.traffic_matrix != "forecast"
                                or result.termination[local, j] == Termination.NO_ROUTE
                            ):
                                # Traffic without a weighted continuation has no edge
                                # drop. On paths laid for a forecast it is a demand
                                # that did not fit then.
                                path += lost - sum(item.units for item in routed)
                        else:
                            path = int(result.source_drops[local, j]) + edge_path
                            if result.termination[local, j] == Termination.NO_ROUTE:
                                path += reference - int(result.admitted[local, j])
                            elif source is not None:
                                path += int(source._path_refused[0, j])
                            else:
                                path += int(result._path_refused[local, j])
                        values = reference, arrived, lost - path, path, 0
                    leaf_values[:, i, leaf_positions[pos]] = values
                    totals[:, i, pos[0]] += values
                if request.delay_bounds:
                    if source is not None:
                        delay_within.append(replay_delay)
                    else:
                        assert result._delay_within is not None
                        row = result._delay_within[local]
                        assert row is not None
                        delay_within.append(_delay_readings(request, row, totals[0, i]))
                if case_evidence is not None or selected is not None:
                    scope_totals = tuple(
                        tuple(
                            map(int, totals[:4, i, members].sum(axis=1, dtype=object))
                        )
                        for members in scope_positions
                    )
                    if case_evidence is not None:
                        entry = case_evidence[i]
                        assert entry is not None
                        case_evidence[i] = replace(entry, scope_totals=scope_totals)
                    if selected is not None:
                        loss = sum(a - b for a, b, _, _ in scope_totals)
                        if selected.considers(study_index, i, offset + i, loss):
                            if scoped is not None:
                                values = scoped.case(i)
                            else:
                                loads_here = ScopeLoads(request, 1)
                                loads_here.add(0, result, local)
                                values = loads_here.case(0)
                            selected.keep(study_index, i, values)
            if result is not None:
                for name, cells in _reading_values(
                    bound,
                    request,
                    result,
                    end - start,
                    positions,
                    start,
                    drops=outputs.drops_by_edge,
                ):
                    readings[name].update(cells)
        declared, resolved, discarded, discard_reasons = _accounting(
            request, first.accounting
        )
        readings = _case_outputs(
            tuple(map(int, request.network.link_rows)),
            len(cases),
            positions,
            readings,
            failures,
        )
        studies.append(
            ResultStudy(
                study.name,
                tuple("failed" if i in failures else "ok" for i in range(len(cases))),
                _read_only(totals[0]),
                _read_only(totals[1]),
                _read_only(totals[2]),
                _read_only(totals[3]),
                _read_only(totals[4]),
                None if loads is None else _read_only(loads[..., 0]),
                None if loads is None else _read_only(loads[..., 1]),
                declared,
                resolved,
                discarded,
                discard_reasons,
                case_outputs=readings,
                kind=study.kind,
                state=study.state,
                fullest=tuple(fullest),
                delay_within=tuple(delay_within) if request.delay_bounds else None,
                leaves=request.leaves,
                leaf_amounts=dict(zip(_NAMES, leaf_values, strict=True)),
                evidence=None if case_evidence is None else tuple(case_evidence),
                **({} if scoped is None else scoped.fields()),
            )
        )
        offset += len(cases)
    if healthy is None:
        # The question has no healthy case, so its weights need not cover one.
        healthy = _place(
            bound,
            query,
            (Case(),),
            replace(_placement_options(request, outputs), delay_distribution=False),
            workers,
            check_weights=False,
            case_label=lambda _: f"question {request.question!r}, healthy reference",
        )
    if not outputs.loads:
        kept = replace(healthy.outputs, loads=None, scope_loads=None)
        healthy = replace(healthy, outputs=kept)
    if outputs.reference_cost:
        healthy = replace(
            healthy, reference_cost=_reference_costs(bound.rosters[query.demands])
        )
    return Result(request.token, bound.q, tuple(studies), native=healthy)


def _unsupported_delay(
    request: Request, reason: str
) -> tuple[int | DelayRefusal, ...] | None:
    if not request.delay_bounds:
        return None
    positions = {leaf.demand for leaf in request.leaves}
    out = []
    for bound in request.delay_bounds:
        demand = next((i for i in bound.positions if i in positions), None)
        out.append(0 if demand is None else DelayRefusal("not-covered", demand, reason))
    return tuple(out)
