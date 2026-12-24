"""Native result selection across analyses, independent of JSON detail selection."""

import gc
from fractions import Fraction

import netgraph_core as ngc
import numpy as np
import pytest

import ngraph as t3api
from ngraph import Case, Flow, Outputs
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.forwarding_inputs import declared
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
