"""Explicit routes resolve once on enabled nominal links and replay fixed paths."""

from copy import deepcopy

import pytest

from ngraph import (
    Flow,
    ForwardingModel,
    InputTypeError,
    Outputs,
    PinnedRoutes,
    RouteSpec,
)
from ngraph.analysis.placement import PlacementQuery
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand, Split, Unplaced
from tests.controller.helpers import labels, physical_case
from tests.forwarding_inputs import declared
from tests.placement_fixture import placement_readings
from tests.prepared import direction_name, link_columns, prepare_network

SHORT = RouteSpec(nodes=(0, 1, 2), weight=3)
LONG = RouteSpec(nodes=(0, 3, 2), weight=2)
SINGLE_FLOW = Flow((0,), (2,))
LINKS = ((0, 1, 6, 1), (0, 3, 4, 9), (1, 2, 6, 1), (3, 2, 4, 9))


def _network(*, parallel=False, extra_source=False):
    if parallel:
        links = (LINKS[0], (0, 1, 1, 50), *LINKS[1:])
    else:
        links = LINKS
    if extra_source:
        return Network(
            ("A", "B", "C", "D", "A2"), *link_columns((*links, (4, 1, 1, 1)))
        )
    return Network(("A", "B", "C", "D"), *link_columns(links))


def _prepared(routes, *, network=None, flow=SINGLE_FLOW, volume=10, excluded_links=()):
    declarations = {f"r{i}": route for i, route in enumerate(routes)}
    model = ForwardingModel(PinnedRoutes(tuple(declarations)), routes=declarations)
    demands = (Demand("d", volume, flow, forwarding=declared(model)),)
    return prepare_network(
        _network() if network is None else network,
        demands={"load": demands},
        excluded_links=excluded_links,
    )


def _place(prepared, excluded=()):
    case = physical_case(prepared, links=excluded)
    result = PlacementQuery("load").run(
        prepared,
        cases=(case,),
        workers=1,
        outputs=Outputs(edge_flows=True, drops_by_edge=True),
    )
    return placement_readings(prepared, "load", result)


def _flows(prepared, state):
    (row,) = state.rows
    return {
        (
            labels(prepared.network)[ref.link],
            direction_name(prepared.network, ref),
        ): int(units)
        for ref, units in zip(
            prepared._topology.edge_refs, row.result.edge_flows, strict=True
        )
        if units
    }


class TestPlacement:
    def test_uses_every_pinned_route(self):
        prepared = _prepared((SHORT, LONG))
        state = _place(prepared)
        assert state.totals.delivered_units == 10
        assert _flows(prepared, state) == {
            ("A|B|0", "forward"): 6,
            ("B|C|0", "forward"): 6,
            ("A|D|0", "forward"): 4,
            ("D|C|0", "forward"): 4,
        }

    def test_pins_traffic_off_the_cheapest_route(self):
        prepared = _prepared((LONG,))
        state = _place(prepared)
        assert state.totals.delivered_units == 4
        assert _flows(prepared, state) == {
            ("A|D|0", "forward"): 4,
            ("D|C|0", "forward"): 4,
        }

    def test_broken_route_carries_nothing_and_does_not_reroute(self):
        prepared = _prepared((SHORT,))
        assert _place(prepared, ("B|C|0",)).totals.delivered_units == 0
        assert _place(prepared).totals.delivered_units == 6

    def test_surviving_routes_still_carry_their_share(self):
        prepared = _prepared((SHORT, LONG))
        assert _place(prepared, ("B|C|0",)).totals.delivered_units == 4

    def test_edge_form_selects_a_specific_parallel_link(self):
        network = _network(parallel=True)
        cheap = _prepared(
            (RouteSpec(links=(0, 3)),),
            network=network,
        )
        pricey = _prepared(
            (RouteSpec(links=(1, 3)),),
            network=network,
        )
        assert _place(cheap).totals.delivered_units == 6
        assert _place(pricey).totals.delivered_units == 1

    def test_node_form_prefers_the_cheapest_parallel_link(self):
        network = _network(parallel=True)
        prepared = _prepared((SHORT,), network=network)
        assert _flows(prepared, _place(prepared)) == {
            ("A|B|0", "forward"): 6,
            ("B|C|0", "forward"): 6,
        }


class TestResolution:
    def test_rejects_non_adjacent_hop(self):
        with pytest.raises(ValueError, match="no usable physical hop.*(?:A->C|0->2)"):
            _prepared((RouteSpec(nodes=(0, 2)),))
        assert _place(_prepared((SHORT,))).totals.delivered_units == 6

    def test_rejects_unknown_node(self):
        with pytest.raises(ValueError, match="unknown node.*99"):
            _prepared((RouteSpec(nodes=(0, 1, 99, 2)),))
        assert _prepared((SHORT,))._topology.graph.num_nodes() == 4

    def test_rejects_unknown_link(self):
        with pytest.raises(ValueError, match="unknown physical link.*99"):
            _prepared((RouteSpec(links=(99,), head=0),))
        assert _prepared((SHORT,))._topology.graph.num_edges() == 8

    def test_rejects_edge_not_leaving_the_reached_node(self):
        with pytest.raises(
            ValueError, match="link does not continue from the sending node"
        ):
            _prepared((RouteSpec(links=(3,), head=0),))
        assert _prepared((SHORT,)).rosters["load"]._demands[0].nominal_units == 10

    def test_rejects_route_with_wrong_endpoints(self):
        with pytest.raises(ValueError, match="destination|end"):
            _prepared((RouteSpec(nodes=(0, 1)),))
        assert _place(_prepared((SHORT,))).totals.delivered_units == 6

    @pytest.mark.parametrize("nodes", [(0, 1, 0, 1, 2), (0, 1, 0, 3, 2)])
    def test_rejects_route_revisiting_a_node(self, nodes):
        with pytest.raises(ValueError, match="duplicate member|node.*repeated"):
            _prepared((RouteSpec(nodes=nodes),))
        assert _prepared((SHORT,)).rosters["load"]._demands


class TestSpec:
    def test_requires_exactly_one_form(self):
        with pytest.raises(ValueError, match="exactly one"):
            RouteSpec(head="A")
        with pytest.raises(ValueError, match="exactly one"):
            RouteSpec(nodes=(0, 1), links=(0,))
        assert RouteSpec(nodes=(0, 1)).nodes == (0, 1)

    def test_requires_two_nodes(self):
        with pytest.raises(ValueError, match="at least two nodes"):
            _prepared((RouteSpec(nodes=(0,)),))
        assert _place(_prepared((SHORT,))).totals.delivered_units == 6


class TestEndpointConstraints:
    def test_singleton_pair_is_supported(self):
        assert _place(_prepared((SHORT,))).totals.delivered_units == 6

    def test_rejects_route_for_another_resolved_pair(self):
        network = _network(extra_source=True)
        with pytest.raises(ValueError, match="head|source"):
            _prepared(
                (SHORT,),
                network=network,
                flow=Split((Flow((0,), (2,)), Flow((4,), (2,)))),
            )
        assert _place(_prepared((SHORT,), network=network)).totals.delivered_units == 6


def _parallel_network():
    return Network(
        ("A", "B", "C"),
        (0, 0, 1),
        (1, 1, 2),
        (6, 7, 100),
        (1, 2, 1),
    )


class TestExcludedLinks:
    def test_node_hop_skips_excluded_link(self):
        prepared = _prepared((SHORT,), network=_parallel_network(), excluded_links=(0,))
        assert _flows(prepared, _place(prepared)) == {
            ("A|B|1", "forward"): 7,
            ("B|C|0", "forward"): 7,
        }

    def test_naming_an_excluded_direction_is_an_error(self):
        with pytest.raises(ValueError, match="direction has capacity 0 or is excluded"):
            _prepared(
                (RouteSpec(links=(0, 2)),),
                network=_parallel_network(),
                excluded_links=(0,),
            )
        assert (
            _place(
                _prepared((SHORT,), network=_parallel_network(), excluded_links=(0,))
            ).totals.delivered_units
            == 7
        )

    def test_hop_with_only_excluded_links_is_an_error(self):
        network = _parallel_network()
        with pytest.raises(ValueError, match="no usable physical hop.*(?:A->B|0->1)"):
            _prepared((SHORT,), network=network, excluded_links=(0, 1))
        assert (
            _place(
                _prepared((SHORT,), network=network, excluded_links=(0,))
            ).totals.delivered_units
            == 7
        )

    def test_explicit_failure_never_selects_nominal_alternative(self):
        network = _parallel_network()
        prepared = _prepared((SHORT,), network=network)
        assert _place(prepared).totals.delivered_units == 6
        assert _place(prepared, ("A|B|0",)).totals.delivered_units == 0
        assert _place(prepared).totals.delivered_units == 6


class TestTypedHops:
    def test_typed_route_rejects_non_index_hops(self):
        with pytest.raises(InputTypeError) as err:
            RouteSpec(nodes=(0, [1], 2))
        assert err.value.path == ("nodes", 1) and err.value.value == [1]
        assert _prepared((SHORT,)).rosters["load"]._demands


class TestDiscardedRouteShare:
    def test_unplaced_leaf_preserves_discarded_share(self):
        prepared = _prepared((SHORT,), flow=Unplaced("empty_selection"), volume=5)
        value = prepared.rosters["load"]
        assert value.leaves == ()
        assert value.accounting[0].declared == value.accounting[0].discarded == 5
        assert value.accounting[0].discards[0].reason == "empty_selection"


class TestRouteReuse:
    def test_repeated_placements_track_changing_failures(self):
        prepared = _prepared((deepcopy(SHORT), deepcopy(LONG)))
        outcomes = [
            _place(prepared, excluded).totals.delivered_units
            for excluded in ((), ("B|C|0",), (), ("A|D|0",), ("B|C|0", "A|D|0"), ())
        ]
        assert outcomes == [10, 4, 10, 6, 0, 10]
