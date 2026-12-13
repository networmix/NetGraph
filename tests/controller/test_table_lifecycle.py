"""Only computed cases ask the controller to build another table."""

from dataclasses import replace

import pytest

from ngraph import Case, Outputs
from ngraph.analysis import controller
from ngraph.analysis.placement import PlacementQuery
from ngraph.model._typed_network import Network
from tests.controller.helpers import controller_inputs, demand, physical_case
from tests.controller.test_tables import WCMP_SCOPE, wcmp_scope_tree


@pytest.mark.parametrize("scope", ["next_hop", "group"])
def test_tables_are_built_per_computing_case_only(scope, monkeypatch):
    trees = {"g": wcmp_scope_tree()} if scope == "group" else {}
    config = controller_inputs(
        WCMP_SCOPE,
        "^(P|Q)(A|B)[12]$",
        "^DC",
        [demand("^DC$", "^DCB$", 100)],
        scope=scope,
        q=1,
        trees=trees,
    )
    net = config.network
    with_facts = Network(
        net.node_names,
        net.link_source,
        net.link_target,
        tuple(map(tuple, net.link_capacity)),
        tuple(map(tuple, net.link_metric)),
        node_local_repair=(False,) * len(net.node_names),
    )
    prep = replace(config, network=with_facts).prepare()
    built = []
    real = controller.destination_table

    def counting(*args, **kwargs):
        built.append(kwargs.get("context", ""))
        return real(*args, **kwargs)

    monkeypatch.setattr(controller, "destination_table", counting)
    query = PlacementQuery("d")
    base = query.run(prep, workers=1, outputs=Outputs(forwarding=True))
    outage = physical_case(prep, links=("PA1|PB1|0",))
    assert built == []
    installed = base.outputs.forwarding[0]
    installed._run(cases=(Case(), outage), workers=1)
    assert built == []
    computed = query.run(prep, cases=(Case(), outage), workers=1)
    assert computed.cases == (Case(), outage)
    assert len(built) == 1 and "case-000001" in built[0]
