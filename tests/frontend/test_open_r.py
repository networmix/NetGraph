"""Static Open/R forwards with the settled metrics in the model request."""

import netlab_model as n
import pytest

from ngraph import Outputs
from ngraph.frontend import run

pytestmark = pytest.mark.skipif(
    not hasattr(n.TimeRequest, "open_r_timers"), reason="requires Model with Open/R"
)


@pytest.mark.parametrize(
    ("other", "expected"), [(10, [0, 10]), (12, [5, 5]), (15, [10, 0])]
)
def test_combined_receivers_charge_a_node_drain_once(other, expected):
    # B costs max(1, 2+10) during maintenance. Another +10 on the address
    # would send all traffic to C even when the path to C costs 15.
    model = n.build_model(
        {
            "units": {"resolution": 1},
            "network": {
                "nodes": {name: {} for name in "SBC"},
                "links": {
                    "sb": {
                        "ends": ["S", "B"],
                        "capacity": 20,
                        "metric": {"S": 1, "B": 2},
                    },
                    "sc": {"ends": ["S", "C"], "capacity": 20, "metric": other},
                },
            },
            "domains": {
                "net": {
                    "nodes": "**",
                    "forwarding": {"routing": "open_r"},
                    "drain": {"soft": {"metric": 10}},
                }
            },
            "maintenance": {
                "work": {"select": {"nodes": "B"}, "phases": [{"drain": "soft"}]}
            },
            "demands": {
                "d": {
                    "source": "S",
                    "destination": ["B", "C"],
                    "mode": "combine",
                    "rate": 10,
                }
            },
            "questions": {
                "q": {"type": "placement", "demands": "d", "maintenance": ["work"]}
            },
        }
    )
    request = n.ask(model, "q")
    result = run(request, outputs=Outputs(loads=True), workers=1)
    n.attach(model, request, result)
    healthy, maintenance = result.studies
    assert healthy.from_b.tolist() == [[10, 0]]
    assert maintenance.from_b.tolist() == [expected]
    assert not healthy.from_a.any() and not maintenance.from_a.any()
