"""Native result selection across analyses, independent of JSON detail selection."""

import gc
from fractions import Fraction

import netgraph_core as ngc
import numpy as np
import pytest

import ngraph as t3api
from ngraph import Case, Flow, Outputs
from ngraph.analysis.capacity import CapacityQuery
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import declared
from tests.placement_fixture import network_of
from tests.prepared import prepare

PAIR = (Flow((0,), (1,)),)


def prepared(model=None, *, volume=4, capacity_=10):
    net = Network(("s", "t"), (0,), (1,), (capacity_,), (3,))
    spec = Demand(
        "d",
        volume,
        Flow((0,), (1,)),
        forwarding=declared(ngc.FlowPolicyConfig(routing=model or ngc.ShortestPaths())),
    )
    return prepare(net, demands={"d": (spec,)}, units=UnitsSettings(1))


def values(value):
    """Fold every property of native records, including nested tunnel plans."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, Fraction):
        return (value.numerator, value.denominator)
    if hasattr(value, "name"):
        return value.name
    properties = [k for k, v in vars(type(value)).items() if isinstance(v, property)]
    if properties:
        return {k: values(getattr(value, k)) for k in properties}
    return tuple(values(v) for v in value)


def run_query(kind, selected, details):
    model = ngc.ShortestPaths()
    prep = prepared(model)
    if kind == "capacity_pinned":
        import ngraph as ng

        model = ng.ForwardingModel(
            ng.PinnedRoutes(("route",)),
            routes={"route": ng.RouteSpec(links=(0,), head=0)},
        )
    if kind.startswith("capacity"):
        analysis = CapacityQuery(
            [*PAIR, *PAIR] if kind == "capacity_pairs" else PAIR,
            model
            if kind == "capacity_pinned"
            else declared(ngc.FlowPolicyConfig(routing=model)),
            offer=4,
        ).run(
            prep,
            workers=1,
            outputs=Outputs(
                edge_flows=selected.edge_flows,
                residual=selected.residual,
                edge_reservations=selected.edge_reservations,
                saturated_boundary_edges=selected.saturated_boundary_edges,
                min_cut=selected.min_cut,
                by_source=selected.by_source or details,
                forwarding=selected.program,
                by_tunnel=details,
                plan=details,
                calls=details,
                drops_by_edge=details,
            ),
        )
        assert analysis.delivered.tolist() == (
            [[4, 4]] if kind == "capacity_pairs" else [[4]]
        )
        return analysis, None
    raise AssertionError(kind)


@pytest.mark.parametrize(
    "kind",
    [
        "capacity",
        "capacity_pairs",
        "capacity_pinned",
    ],
)
@pytest.mark.parametrize("details", [False, True])
@pytest.mark.parametrize(
    "edge_flag",
    [
        None,
        "edge_flows",
        "residual",
        "edge_reservations",
        "saturated_boundary_edges",
        "min_cut",
        "all",
    ],
)
def test_all_four_native_requests_and_details(kind, details, edge_flag):
    common = None
    held = []
    for program, by_source in (
        (False, False),
        (True, False),
        (False, True),
        (True, True),
    ):
        selected = ngc.OutputOptions(
            program=program,
            by_source=by_source,
            edge_flows=edge_flag in ("edge_flows", "all"),
            residual=edge_flag in ("residual", "all"),
            edge_reservations=edge_flag in ("edge_reservations", "all"),
            saturated_boundary_edges=edge_flag in ("saturated_boundary_edges", "all"),
            min_cut=edge_flag in ("min_cut", "all"),
        )
        analysis, results = run_query(kind, selected, details)
        if results is None:
            out = analysis.outputs
            assert (out.forwarding is not None) is program
            assert (out.by_source is not None) is (by_source or details)
            if out.by_source is not None:
                assert [
                    (rows[0].admitted, rows[0].delivered) for rows in out.by_source[0]
                ] == [(10, 10) if kind == "sensitivity" else (4, 4)] * len(
                    analysis.rows
                )
            for name in (
                "edge_flows",
                "residual",
                "edge_reservations",
                "saturated_boundary_edges",
                "min_cut",
            ):
                assert (getattr(out, name) is not None) is getattr(selected, name)
            summary = (
                analysis.requested.tolist(),
                analysis.delivered.tolist(),
                analysis.source_drops.tolist(),
                analysis.edge_drops.tolist(),
            )
            if common is None:
                common = summary
            else:
                assert summary == common
            continue

        assert analysis.outputs.native is selected
        assert analysis.outputs.details is details
        snapshots = []
        for result in results:
            assert (result.program is not None) == program
            assert (result.by_source is not None) == (by_source or details)
            full = values(result)
            if by_source or details:
                (source,) = result.by_source
                assert source.delivered == result.delivered
            snapshots.append(
                {k: v for k, v in full.items() if k not in ("program", "by_source")}
            )
            held.append((result, full))
        if common is None:
            common = snapshots
        else:
            assert snapshots == common
    gc.collect()
    assert all(values(result) == snapshot for result, snapshot in held)


@pytest.mark.parametrize("admission", ["controlled", "none"])
@pytest.mark.parametrize("details", [False, True])
@pytest.mark.parametrize(
    "edge_flag",
    [
        None,
        "edge_flows",
        "residual",
        "edge_reservations",
        "saturated_boundary_edges",
        "min_cut",
        "all",
    ],
)
def test_placement_readings_preserve_amounts_and_keep_only_requested_outputs(
    admission, details, edge_flag
):
    config = ngc.FlowPolicyConfig(
        routing=ngc.ShortestPaths(),
        admission=ngc.Admission.LOSSLESS
        if admission == "controlled"
        else ngc.Admission.LOSSY,
    )
    net = Network(("s", "t"), (0,), (1,), (10,), (3,))
    traffic = Demand("d", 4, Flow((0,), (1,)), forwarding=declared(config))
    prep = prepare(net, demands={"d": (traffic,)}, units=UnitsSettings(1))
    held = []
    for program, by_source in (
        (False, False),
        (True, False),
        (False, True),
        (True, True),
    ):
        names = (
            "edge_flows",
            "residual",
            "edge_reservations",
            "saturated_boundary_edges",
            "min_cut",
        )
        flags = Outputs(
            forwarding=program,
            by_source=by_source or details,
            by_tunnel=details,
            calls=details,
            **{name: edge_flag in (name, "all") for name in names},
        )
        result = PlacementQuery("d").run(prep, workers=1, outputs=flags)
        assert (
            result.requested.tolist()
            == result.admitted.tolist()
            == result.delivered.tolist()
            == [[4]]
        )
        assert result.edge_drops.tolist() == result.source_drops.tolist() == [[0]]
        for name in (*names, "forwarding", "by_source", "by_tunnel", "calls"):
            assert (getattr(result.outputs, name) is not None) is getattr(flags, name)
        if by_source or details:
            assert result.outputs.by_source[0, 0][0].delivered == 4
        if program:
            assert result.outputs.forwarding[0].programs[0].sources == (0,)
        held.append(result)
    gc.collect()
    assert all(value.delivered.tolist() == [[4]] for value in held)


@pytest.mark.parametrize(
    "model,program,source",
    [
        (ngc.ShortestPaths(), False, True),
        (ngc.DistributedTE(ngc.TunnelCount(1)), True, False),
        (ngc.CentralizedTE(source_allocation=ngc.SourceAllocation.EQUAL), True, False),
        (
            ngc.CentralizedTE(source_allocation=ngc.SourceAllocation.OPTIMIZED),
            False,
            False,
        ),
        (
            ngc.CentralizedTE(
                source_allocation=ngc.SourceAllocation.OPTIMIZED,
                tunnel_count=ngc.TunnelCount(1),
            ),
            True,
            False,
        ),
    ],
)
def test_cost_reports_request_only_the_fields_they_read(
    model, program, source, monkeypatch
):
    prep = prepared(model)
    config = prep.rosters["d"]._demands[0].config
    constructor = ngc.OutputOptions
    calls = []

    def spy(**kwargs):
        calls.append(kwargs)
        return constructor(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ngc, "OutputOptions", spy)
        default = PlacementQuery("d").run(prep, workers=1)
        (default_options,) = calls
        assert not default_options["program"] and not default_options["by_source"]
        calls.clear()
        placed = PlacementQuery("d").run(
            prep, workers=1, outputs=Outputs(cost_distribution=True)
        )
    assert default.delivered.tolist() == placed.delivered.tolist() == [[4]]
    assert default.outputs.cost_distribution is None
    assert placed.outputs.by_source is None and placed.outputs.forwarding is None
    placement_program = program or isinstance(model, ngc.CentralizedTE)
    assert [
        (opts.get("program", False), opts.get("by_source", False)) for opts in calls
    ] == [(placement_program, source)]
    report = placed.outputs.cost_distribution[0, 0]
    assert report.kind == "delivered_by_path_cost"
    assert [(b.cost, b.delivered_units) for b in report.bins] == [(3, 4)]

    observed = []
    evaluate = ngc.evaluate_demand

    def inspect(graph, sources, destinations, options):
        observed.append((options.outputs.program, options.outputs.by_source))
        return evaluate(graph, sources, destinations, options)

    query = CapacityQuery(
        PAIR,
        declared(config),
        offer=4,
        design_demand=4 if isinstance(declared(config), t3api.Mesh) else None,
    )
    with monkeypatch.context() as patch:
        patch.setattr(ngc, "evaluate_demand", inspect)
        capacity_answer = query.run(
            prep, workers=1, outputs=Outputs(cost_distribution=True)
        )
    assert observed == [(program, source)]
    assert capacity_answer.delivered.tolist() == [[4]]
    assert (
        capacity_answer.outputs.forwarding is None
        and capacity_answer.outputs.by_source is None
    )
    report = capacity_answer.outputs.cost_distribution[0, 0]
    assert (
        sum(getattr(b, "delivered_units", getattr(b, "units", 0)) for b in report.bins)
        == 4
    )


@pytest.mark.parametrize("by_source", [False, True])
def test_replay_baseline_uses_live_programs(by_source):
    net = Network(("S", "T", "U"), (0, 0, 2), (1, 2, 1), (10, 10, 10), (1, 2, 2))
    traffic = Demand(
        "d", 10, Flow((0,), (1,)), t3api.ForwardingModel(t3api.ShortestPaths())
    )
    prep = prepare(net, demands={"d": (traffic,)}, units=UnitsSettings(1))
    source = PlacementQuery("d").run(
        prep, outputs=Outputs(forwarding=True, by_source=by_source)
    )
    installed = source.outputs.forwarding[0]
    cases = (Case(), Case(links=(0,)))
    computed = PlacementQuery("d").run(prep, cases=cases, workers=2)
    replayed = installed._run(
        cases=cases, workers=2, outputs=Outputs(by_source=by_source)
    )
    assert computed.delivered.tolist() == [[10], [10]]
    assert replayed.delivered.tolist() == [[10], [0]]
    assert replayed.requested.tolist() == [[10], [10]]
    assert (replayed.outputs.by_source is not None) is by_source
    if by_source:
        assert [
            sum(s.delivered for s in entries)
            for entries in replayed.outputs.by_source[:, 0]
        ] == [10, 0]


def test_shortest_report_never_materializes_records(monkeypatch):
    def forbidden(*args):
        raise AssertionError("cost report materialized records")

    monkeypatch.setattr(ngc.FlowPolicy, "records", forbidden)
    prep = prepared()
    result = PlacementQuery("d").run(
        prep, workers=1, outputs=Outputs(cost_distribution=True)
    )
    assert [
        (b.cost, b.delivered_units) for b in result.outputs.cost_distribution[0, 0].bins
    ] == [(3, 4)]
    assert result.outputs.forwarding is None


@pytest.mark.parametrize("part", ["priority", "row"])
def test_baseline_capture_failure_does_not_publish_partial_forwarding(
    monkeypatch, part
):
    from ngraph.analysis import placement

    prep = prepared()
    stopped = []

    def fail_priority(value, programs, *context):
        assert tuple(int(row.admitted) for row in value.rows.values()) == (4,)
        assert all(program is not None for program in programs)
        assert tuple(value.rows) == (0,)
        stopped.append(value)
        raise MemoryError("source capture")

    def fail_row(admitted, termination, unassigned):
        assert (admitted, termination, unassigned) == (4, t3api.Termination.COMPLETE, 0)
        stopped.append(admitted)
        raise MemoryError("source capture")

    with monkeypatch.context() as patch:
        if part == "priority":
            patch.setattr(placement, "_CapturedPriority", fail_priority)
        else:
            patch.setattr(placement, "_InstalledRow", fail_row)
        with pytest.raises(MemoryError, match="source capture"):
            PlacementQuery("d").run(prep, outputs=Outputs(forwarding=True))
    assert len(stopped) == 1
    valid = PlacementQuery("d").run(prep, outputs=Outputs(forwarding=True))
    replayed = valid.outputs.forwarding[0]._run()
    assert replayed.delivered.tolist() == replayed.admitted.tolist() == [[4]]
    assert replayed.termination.tolist() == [[t3api.Termination.COMPLETE]]


@pytest.mark.parametrize("kind", ["placement", "capacity"])
def test_unequal_source_amounts_use_static_costs_not_hop_counts(kind):
    net = network_of((("s0", "t", 30, 1), ("s1", "x", 30, 1), ("x", "t", 30, 2)))
    prep = prepare(
        net,
        demands={
            "d": (
                Demand(
                    "d",
                    21,
                    Flow((0, 1), (2,)),
                    forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
                ),
            )
        },
        units=UnitsSettings(1),
    )
    if kind == "placement":
        result = PlacementQuery("d").run(
            prep,
            outputs=Outputs(cost_distribution=True, by_source=True, drops_by_edge=True),
        )
    else:
        result = CapacityQuery(
            (Flow((0, 1), (2,)),),
            t3api.ForwardingModel(t3api.ShortestPaths()),
            offer=21,
        ).run(prep, outputs=Outputs(cost_distribution=True, by_source=True))
    assert [
        (b.cost, b.delivered_units) for b in result.outputs.cost_distribution[0, 0].bins
    ] == [(1, 11), (3, 10)]
    assert result.outputs.forwarding is None
    assert [s.delivered for s in result.outputs.by_source[0, 0]] == [11, 10]


@pytest.mark.parametrize(
    "selected", [ngc.OutputOptions(), ngc.OutputOptions(by_source=True, program=True)]
)
def test_wide_totals_keep_exact_requested_and_unadmitted_units(selected):
    net = Network(("s", "t"), (0,), (1,), (2**60,), (1,))
    demands = tuple(
        Demand(
            f"d{i}",
            2**61,
            Flow((0,), (1,)),
            forwarding=t3api.ForwardingModel(t3api.ShortestPaths()),
        )
        for i in range(9)
    )
    prep = prepare(net, demands={"d": demands}, units=UnitsSettings(1))
    result = PlacementQuery("d").run(
        prep, outputs=Outputs(by_source=selected.by_source, forwarding=selected.program)
    )
    reference = tuple(map(int, result.reference))
    delivered = tuple(map(int, result.delivered[0]))
    assert sum(reference) == 9 * 2**61
    assert sum(delivered) == 2**60
    assert (
        sum(ask - units for ask, units in zip(reference, delivered, strict=True))
        == 17 * 2**60
    )
    share, extra = divmod(2**60, 9)
    assert delivered == tuple(share + (i < extra) for i in range(9))
    assert result.q == 1


def test_missing_source_rows_refuse_inconsistent_report_requests():
    from ngraph.analysis.costs import cost_distribution

    prep = prepared()
    topology = prep._physical
    config = prep.rosters["d"]._demands[0].config
    native = ngc.evaluate_demand(
        topology.graph,
        PAIR[0].sources,
        PAIR[0].destinations,
        ngc.EvaluationOptions(config, offer=4),
    )
    assert native.by_source is None
    with pytest.raises(
        ValueError,
        match="^cost_distribution: shortest-path source rows were not requested$",
    ):
        cost_distribution(
            prep._topology,
            prep.rosters["d"]._demands[0].config,
            native,
            [prep._topology.node_id_by_name["t"]],
            prep._topology.disabled,
        )
    valid = PlacementQuery("d").run(
        prep, outputs=Outputs(by_source=True, cost_distribution=True)
    )
    assert valid.outputs.by_source[0, 0][0].delivered == 4
    assert [
        (b.cost, b.delivered_units) for b in valid.outputs.cost_distribution[0, 0].bins
    ] == [(3, 4)]
