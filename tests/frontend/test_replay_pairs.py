"""Check replay unit boundaries and demand grouping."""

import pytest
from netlab_model import Request, ask, build_model

from tests.prepared import prepare_request


def _request(
    demand: dict[str, object],
    *,
    resolution: int | str = 1,
    group: str = "A",
    disable_u: bool = False,
) -> Request:
    return ask(
        build_model(
            {
                "units": {"resolution": resolution},
                "network": {
                    "nodes": {
                        "s": {"attrs": {"g": "A"}},
                        "t": {"attrs": {"g": group}},
                        "u": {"disabled": True} if disable_u else {},
                    },
                    "links": {"st": {"ends": ["s", "t"], "capacity": 1}},
                },
                "domains": {
                    "net": {"nodes": "**", "forwarding": {"routing": "shortest_paths"}}
                },
                "demands": {"d": {"source": "s", "destination": "t", **demand}},
                "questions": {"fit": {"type": "placement", "demands": "d"}},
            }
        ),
        "fit",
    )


@pytest.mark.parametrize(
    ("rate", "scale", "units"), [(0.3, 5, 2), (0.145, 100, 15), (0.375, 3, 2)]
)
def test_exact_product_rounds_up_like_netgraph(
    rate: float, scale: int, units: int
) -> None:
    request = _request({"rate": rate, "scale": scale})
    assert request.pairs.units().tolist() == [units]
    (accounting,) = prepare_request(request).rosters["fit"].accounting
    assert accounting.declared == units
