"""Output selectors use the same boolean input rule as domain records."""

import pytest
from netlab_model import Refused, build_model

from ngraph import (
    CentralizedTE,
    DistributedTE,
    Mesh,
    Outputs,
    PinnedRoutes,
    ShortestPaths,
)


@pytest.mark.parametrize(
    "field",
    [
        "edge_flows",
        "residual",
        "edge_reservations",
        "saturated_boundary_edges",
        "min_cut",
    ],
)
def test_native_output_fields_use_the_boolean_rule(field):
    def model(flag):
        return build_model(
            {
                "network": {
                    "nodes": {"a": {}, "t": {}},
                    "links": {"path": {"ends": ["a", "t"], "capacity": 2}},
                },
                "questions": {
                    "answer": {
                        "type": "max_flow",
                        "source": "a",
                        "destination": "t",
                        "outputs": {field: flag},
                    }
                },
            }
        )

    for flag in (True, False):
        assert getattr(Outputs(**{field: flag}), field) is flag
    with pytest.raises(ValueError, match=field):
        Outputs(**{field: 0})
    with pytest.raises(Refused, match="undeclared field .outputs."):
        model(True)


@pytest.mark.parametrize(
    "kind,field",
    [
        ("shortest_paths", "multipath"),
        ("shortest_paths", "parallel_edges"),
        ("distributed_te", "parallel_edges"),
        ("centralized_te", "prefer_headroom"),
    ],
)
@pytest.mark.parametrize("raw", [False, True, 0, "false"])
def test_routing_boolean_fields_are_checked_directly(kind, field, raw):
    def make():
        if kind == "centralized_te":
            return CentralizedTE("equal", **{field: raw})
        constructor = ShortestPaths if kind == "shortest_paths" else DistributedTE
        return constructor(**{field: raw})

    if type(raw) is bool:
        assert getattr(make(), field) is raw
    else:
        with pytest.raises(ValueError, match=field):
            make()


@pytest.mark.parametrize("raw", [False, True, 0, "false"])
def test_tunnel_count_up_to_uses_the_shared_flag_rule(raw):
    if type(raw) is bool:
        answer = Mesh("m", 2, CentralizedTE("equal"), up_to=raw)
        assert answer.count == 2 and answer.up_to is raw
    else:
        with pytest.raises(ValueError, match="up_to"):
            Mesh("m", 2, CentralizedTE("equal"), up_to=raw)


def test_pinned_scalar_refusal_has_one_typed_path():
    from ngraph import InputError

    with pytest.raises(InputError) as err:
        PinnedRoutes(("r",), allocation="weighed")
    assert err.value.path == ("allocation",)
    assert err.value.value == "weighed"
    assert PinnedRoutes(("r",), allocation="weighted").routes == ("r",)
