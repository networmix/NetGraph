"""Controller declarations: YAML and Python forms, and every refusal before native work."""

from fractions import Fraction

import netgraph_core as ngc
import pytest

from ngraph import (
    ControllerGroup,
    DirectedLink,
    Flow,
    ForwardingGroup,
    ForwardingModel,
    InputError,
    InputTypeError,
    ShortestPaths,
    WCMPController,
)
from ngraph.analysis.placement import PlacementQuery
from ngraph.analysis.units import UnitsSettings
from ngraph.model._typed_network import Network
from ngraph.model.demand import Demand
from tests.controller.helpers import (
    controller_config,
    controller_inputs,
    delivered,
    demand,
    network,
    prepared,
    row,
    tree,
)
from tests.prepared import prepare

LINE = [("S", "U", 10), ("U", "T", 10)]


@pytest.mark.parametrize(
    ("value", "stored"),
    [
        (2, Fraction(2)),
        (1.5, Fraction(3, 2)),
        (0.5, Fraction(1, 2)),
        (Fraction(3, 2), Fraction(3, 2)),
    ],
)
def test_exact_shares_from_python(value, stored):
    assert ControllerGroup(value, DirectedLink(0, 0)).share == stored


@pytest.mark.parametrize("value", [True, "3/2", "x", "1/0"])
def test_inexact_shares_are_refused_at_construction(value):
    with pytest.raises(InputTypeError) as refusal:
        ControllerGroup(value, DirectedLink(0, 0))
    assert refusal.value.path == ("share",) and refusal.value.value == value


def test_controller_requires_a_typed_routing_domain():
    physical = network(LINE)
    with pytest.raises(InputError, match="routing.igp_domain: empty selection"):
        prepare(
            physical,
            demands={
                "d": (
                    Demand("x", 1, Flow((0,), (1,)), ForwardingModel(WCMPController())),
                )
            },
        )
    with pytest.raises(TypeError, match="igp_domain: expected a collection"):
        WCMPController(igp_domain="^U$")
    # The same graph and declared tree bind when their populations are typed.
    value = controller_inputs(
        LINE,
        "^U$",
        "^(S|T)$",
        [demand("^S$", "^T$", 1)],
        trees={"g": tree("S", (1, [(1, "S|U|0")]))},
    ).prepare()
    assert value.rosters["d"].controller_tables is not None


def test_only_a_declared_controller_is_programmed():
    ecmp = demand("^S$", "^T$", 1, ForwardingModel(ShortestPaths()), id="ecmp")
    native = demand(
        "^S$",
        "^T$",
        1,
        ForwardingModel(ShortestPaths(allocation="weighted"), name="plain"),
        id="native",
    )
    prep = prepared(
        LINE, "^U$", "^(S|T)$", [demand("^S$", "^T$", 1, id="w"), ecmp, native]
    )
    configs = {d.id: d.config.routing for d in prep.rosters["d"]._demands}
    assert isinstance(configs["w|0"], ngc.Pinned)
    # An independently declared weighted shortest path stays unprogrammed.
    assert isinstance(configs["ecmp|0"], ngc.ShortestPaths)
    assert isinstance(configs["native|0"], ngc.ShortestPaths)


@pytest.mark.parametrize(
    ("args", "match"),
    [
        (("^Z$", "^(S|T)$"), "routing.igp_domain: empty selection"),
        (("^(S|U)$", "^(S|T)$"), r"routing.igp_domain: nodes \['S'\] are in both"),
    ],
)
def test_populations_are_nonempty_and_disjoint(args, match):
    with pytest.raises(InputError, match=match):
        prepared(LINE, *args, [demand("^S$", "^T$", 1)])


@pytest.mark.parametrize(
    ("source", "target", "match"),
    [
        ("^S$", "^U$", "destination U is not in routing.bgp_edge"),
        ("^S$", "^(T|R)$", "the WCMP controller needs one destination router"),
        ("^Z$", "^T$", r"sources \['Z'\] are in neither"),
    ],
)
def test_a_programmed_demand_the_domain_cannot_place_is_refused(source, target, match):
    links = [*LINE, ("Z", "U", 10), ("U", "R", 10)]
    with pytest.raises(InputError, match=match):
        prepared(links, "^U$", "^(S|T|R)$", [demand(source, target, 1)])


def test_a_cut_off_source_is_a_native_no_route():
    links = [*LINE, ("B", "U", 10)]
    prep = prepared(
        links,
        "^U$",
        "^(S|T|B)$",
        [demand("^B$", "^T$", 6, id="b"), demand("^(S|B)$", "^T$", 6, id="sb")],
        disabled_links=("B|U|0",),
    )
    rows, analysis = delivered(prep)
    assert int(analysis.delivered[0, 0]) == int(analysis.source_drops[0, 0]) == 0
    assert analysis.requested[0, 0] - analysis.admitted[0, 0] == 6
    assert int(analysis.termination[0, 0]) == int(ngc.Termination.NO_ROUTE)
    # In a multi-source demand the cut-off source's share moves to S.
    assert rows["sb|0"] == 6


GROUPS = [("S", "A", 10), ("S", "C", 10), ("A", "T", 10), ("C", "T", 10)]
SCOPES = ["group", "next_hop", "all_routers"]


def group_prepared(*trees, scope="group", links=GROUPS, demands=None):
    return prepared(
        links,
        "^(A|C)$",
        "^(S|T|R)$",
        demands or [demand("^S$", "^T$", 4)],
        scope=scope,
        trees={f"g{i}": t for i, t in enumerate(trees)},
    )


@pytest.mark.parametrize(
    ("value", "match"),
    [
        (
            tree("Q", (1, [(1, "S|A|0")])),
            r"forwarding_groups\[0\].router: unknown node 4",
        ),
        (
            tree("S", (1, [(1, "S|A|0"), (1, "S|A|0")]), (1, [(1, "S|C|0")])),
            r"children\[1\].edge: 2 from S is also declared",
        ),
        (
            tree("S", (1, [(1, "S|A|0")]), (1, [(1, "S|A|0")])),
            r"groups\[1\].children\[0\].edge: 2 from S is also declared",
        ),
        (
            tree("S", (1, [(1, "A|T|0")]), (1, [(1, "S|C|0")])),
            "does not leave router S",
        ),
        (tree("S", (1, [(1, "S|Q|0")])), "unknown link"),
        (
            tree("S", (0, [(1, "S|A|0")]), (0, [(1, "S|C|0")])),
            "root group shares of router S sum to zero",
        ),
    ],
)
@pytest.mark.parametrize("scope", SCOPES)
def test_tree_declarations_refuse_what_the_input_contract_forbids(scope, value, match):
    with pytest.raises(InputError, match=match):
        group_prepared(value, scope=scope)


@pytest.mark.parametrize(
    ("build", "match"),
    [
        (lambda: tree("S"), "groups: write one or more ControllerGroups"),
        (
            lambda: tree("S", (1, [])),
            "write exactly one of edge and children",
        ),
        (
            lambda: tree("S", (-1, [(1, "S|A|0")])),
            "share: expected a finite nonnegative amount, got -1",
        ),
        (
            lambda: tree("S", (1, [(1, "S|A|0"), (-1, "S|C|0")])),
            "share: expected a finite nonnegative amount, got -1",
        ),
        (
            lambda: tree("S", (1, [(1, [(1, "S|A|0"), (-1, "S|C|0")])])),
            "share: expected a finite nonnegative amount, got -1",
        ),
    ],
)
def test_a_tree_refuses_its_own_shape_where_it_is_built(build, match):
    # A share, a child list and a group list are checked by the record that holds
    # them; the tree against the network is checked at preparation (above).
    with pytest.raises(InputError, match=match):
        controller_config(
            network(GROUPS), "^(A|C)$", "^(S|T)$", "group", {"g": build()}
        )


def test_a_child_has_exactly_one_of_edge_and_children():
    edge = DirectedLink(2, 0)
    for fields in ({"edge": edge, "children": (ControllerGroup(1, edge),)}, {}):
        with pytest.raises(InputError, match="write exactly one of edge and children"):
            ControllerGroup(1, **fields)
    # Control: either one alone is a child.
    assert ControllerGroup(1, edge).edge == edge
    assert ControllerGroup(1, children=(ControllerGroup(1, edge),)).children is not None


def test_one_tree_per_router():
    a = tree("S", (2, [(1, "S|A|0")]), (1, [(1, "S|C|0")]))
    b = tree("S", (1, [(1, "S|A|0")]), (2, [(1, "S|C|0")]))
    with pytest.raises(
        ValueError,
        match="router .* is named twice",
    ):
        group_prepared(a, b)
    # Control: trees at two routers.
    links = [*GROUPS, ("R", "A", 10), ("R", "C", 10)]
    two = group_prepared(
        a,
        tree("R", (1, [(1, "R|A|0")]), (1, [(1, "R|C|0")])),
        links=links,
        demands=[demand("^S$", "^T$", 4), demand("^R$", "^T$", 4, id="r")],
    )
    assert two.rosters["d"].controller_tables is not None


@pytest.mark.parametrize("scope", SCOPES)
def test_a_positive_share_with_only_zero_children_is_refused_in_every_scope(
    scope,
):
    bad = tree("S", (1, [(1, "S|A|0")]), (1, [(0, "S|C|0")]))
    with pytest.raises(
        ValueError,
        match=r"forwarding_groups\[0\].groups\[1\]: a positive share at router S has only zero child shares",
    ):
        group_prepared(bad, scope=scope)
    nested = tree("S", (1, [(1, [(0, "S|A|0"), (0, "S|C|0")])]))
    with pytest.raises(
        ValueError, match=r"groups\[0\].children\[0\]: a positive share"
    ):
        group_prepared(nested, scope=scope)


@pytest.mark.parametrize("scope", SCOPES)
def test_zero_children_beside_positive_ones_and_zero_share_subtrees_are_valid(scope):
    # A zero child beside a positive sibling is valid; it carries nothing.
    zero_child = group_prepared(
        tree("S", (1, [(1, "S|A|0"), (0, "S|C|0")])), scope=scope
    )
    assert zero_child.rosters["d"].controller_tables is not None
    # A zero-share subtree is validated but not normalized: its all-zero children are fine.
    zero_parent = group_prepared(
        tree("S", (1, [(1, "S|A|0")]), (0, [(0, "S|C|0")])), scope=scope
    )
    assert zero_parent.rosters["d"].controller_tables is not None
    # ... while a bad reference below a zero share is still refused.
    with pytest.raises(InputError, match="unknown link"):
        group_prepared(tree("S", (1, [(1, "S|A|0")]), (0, [(0, "S|Q|0")])), scope=scope)


def test_a_zero_share_subtree_under_a_positive_root_is_valid():
    links = [("S", "X2", 10), ("S", "X3", 10), ("S", "X4", 10)] + [
        (f"X{i}", "T", 10) for i in (2, 3, 4)
    ]
    value = tree("S", (1, [(1, "S|X2|0"), (0, [(0, "S|X3|0")])]), (1, [(1, "S|X4|0")]))
    prep = prepared(
        links,
        "^X[2-4]$",
        "^(S|T)$",
        [demand("^S$", "^T$", 4)],
        scope="group",
        trees={"g": value},
    )
    assert [w for _, _, w in row(prep, "T", "S")] == [1, 0, 1]


def test_coverage_of_the_programmed_router_members():
    with pytest.raises(
        ValueError, match=r"members missing from the tree \['3 from S'\]"
    ):
        group_prepared(tree("S", (1, [(1, "S|A|0")])))
    links = [*GROUPS, ("S", "X", 10)]
    with pytest.raises(InputError, match=r"leaves that are not members \['4 from S'\]"):
        group_prepared(
            tree("S", (1, [(1, "S|A|0")]), (1, [(1, "S|C|0"), (1, "S|X|0")])),
            links=links,
        )
    with pytest.raises(
        ValueError, match="router S is programmed toward T but declares no tree"
    ):
        group_prepared(tree("A", (1, [(1, "A|T|0")])))
    # A leaf on a disabled link is no member either.
    with pytest.raises(InputError, match=r"leaves that are not members \['4 from S'\]"):
        prepared(
            [*links, ("X", "T", 10)],
            "^(A|C|X)$",
            "^(S|T)$",
            [demand("^S$", "^T$", 4)],
            scope="group",
            trees={
                "g": tree("S", (1, [(1, "S|A|0")]), (1, [(1, "S|C|0"), (1, "S|X|0")]))
            },
            disabled_links=("S|X|0",),
        )


def test_an_unused_tree_under_group_scope_is_refused():
    # wcmp_scope: the DC tree splits equally over the planes; a tree at Q-A1 would
    # program Q-A1 5:1 (480 instead of 160), but Q-A1 is no programmed router.
    from tests.controller.test_tables import WCMP_SCOPE, wcmp_scope_tree

    extra = tree("QA1", (1, [(5, "QA1|QB1|0")]), (1, [(1, "QA1|QB2|0")]))
    with pytest.raises(
        ValueError,
        match="forwarding_groups.QA1: router QA1 is programmed toward no destination",
    ):
        prepared(
            WCMP_SCOPE,
            "^(P|Q)(A|B)[12]$",
            "^DC",
            [demand("^DC$", "^DCB$", 1)],
            scope="group",
            trees={"g0": wcmp_scope_tree(), "g1": extra},
        )
    # Under next_hop the same tree is validated and unused.
    prep = prepared(
        WCMP_SCOPE,
        "^(P|Q)(A|B)[12]$",
        "^DC",
        [demand("^DC$", "^DCB$", 640)],
        trees={"g0": wcmp_scope_tree(), "g1": extra},
    )
    assert delivered(prep)[0] == {"d|0|0": 640}


@pytest.mark.parametrize(
    ("make", "error", "match"),
    [
        (
            lambda: ControllerGroup(1, edge="S|A|0"),
            TypeError,
            "edge: expected DirectedLink",
        ),
        (lambda: ControllerGroup(1, children=("x",)), TypeError, r"children\[0\]"),
        (lambda: ControllerGroup(children=("x",)), TypeError, r"children\[0\]"),
        (
            lambda: ForwardingGroup(
                "",
                (
                    ControllerGroup(
                        children=(ControllerGroup(edge=DirectedLink(0, 0)),)
                    ),
                ),
            ),
            ValueError,
            "router: expected an integer",
        ),
        (
            lambda: ForwardingGroup(0, ("x",)),
            ValueError,
            "groups: write one or more ControllerGroups",
        ),
        (
            lambda: WCMPController(igp_domain="^A$", bgp_edge=(1,)),
            TypeError,
            "igp_domain: expected a collection",
        ),
        (
            lambda: WCMPController("everything"),
            ValueError,
            "scope: expected one of next_hop, group, all_routers",
        ),
        (
            lambda: WCMPController(igp_domain="x"),
            TypeError,
            "igp_domain: expected a collection",
        ),
    ],
)
def test_constructors_refuse_wrong_types_and_an_unknown_scope(make, error, match):
    with pytest.raises(error, match=match):
        make()


@pytest.mark.parametrize("scope", SCOPES)
def test_a_positive_root_whose_children_are_zero_and_zero_is_refused(scope):
    with pytest.raises(
        ValueError,
        match=r"forwarding_groups\[0\].groups\[0\]: a positive share at router S has only zero child shares",
    ):
        group_prepared(tree("S", (1, [(0, "S|A|0"), (0, "S|C|0")])), scope=scope)
    # Control: the same members with one positive child.
    assert (
        group_prepared(tree("S", (1, [(1, "S|A|0"), (0, "S|C|0")])), scope=scope)
        .rosters["d"]
        .controller_tables
    )


@pytest.mark.parametrize(
    ("share", "kind", "reason"),
    [
        ("x", InputTypeError, "expected a finite real number"),
        (-1, InputError, "expected a finite nonnegative amount"),
    ],
)
def test_child_shares_are_checked_below_a_zero_share_too(share, kind, reason):
    control = tree("S", (1, [(1, "S|A|0")]), (0, [(1, "S|C|0")]))
    assert group_prepared(control)
    bad = tree("S", (1, [(1, "S|A|0")]), (0, [(share, "S|C|0")]))
    with pytest.raises(kind) as refusal:
        group_prepared(bad)
    assert type(refusal.value) is kind
    assert (refusal.value.path, refusal.value.value, refusal.value.reason) == (
        ("share",),
        share,
        reason,
    )


@pytest.mark.parametrize("names", [("a", "c", "s", "t"), ("s", "c", "a", "t")])
@pytest.mark.parametrize("members", [1, 2])
def test_group_refusal_names_the_public_router_in_both_node_orders(names, members):
    a, c, s, t = (names.index(name) for name in ("a", "c", "s", "t"))
    net = Network(names, (s, s, a, c), (a, c, t, t), (4,) * 4, (1,) * 4)
    tree = ForwardingGroup(
        s, tuple(ControllerGroup(edge=DirectedLink(i, s)) for i in range(members))
    )
    controller = WCMPController(
        scope="group",
        igp_domain=(a, c),
        bgp_edge=(s, t),
        forwarding_groups=(tree,),
    )
    row = Demand("traffic", 4, Flow((s,), (t,)), ForwardingModel(controller))
    if members == 1:
        with pytest.raises(InputError, match=r"forwarding_groups\.s: router s") as err:
            prepare(net, demands={"d": (row,)}, units=UnitsSettings(1))
        assert err.value.path[-2:] == ("forwarding_groups", "s")
    else:
        bound = prepare(net, demands={"d": (row,)}, units=UnitsSettings(1))
        assert PlacementQuery("d").run(bound).delivered.tolist() == [[4]]
