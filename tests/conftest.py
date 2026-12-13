"""Physical network fixtures with caller-defined indices."""

from dataclasses import replace

import pytest

from ngraph.analysis import preparation
from ngraph.model._typed_network import Network


@pytest.fixture
def diamond_network() -> Network:
    return Network(
        ("A", "B", "C", "D"),
        (0, 0, 1, 2),
        (1, 2, 3, 3),
        (60, 60, 60, 60),
        (1, 1, 1, 1),
    )


def make_asymmetric_diamond() -> Network:
    return Network(
        ("A", "B", "C", "D"),
        (0, 1, 0, 2),
        (1, 3, 2, 3),
        (5, 5, 3, 3),
        (1, 1, 2, 2),
    )


@pytest.fixture
def multi_tier_network() -> Network:
    return Network(
        ("A", "B", "C", "D"),
        (0, 1, 0, 2),
        (1, 3, 2, 3),
        (30, 30, 30, 30),
        (1, 1, 2, 2),
    )


@pytest.fixture
def eligible_zero_service(monkeypatch):
    """Supply an internal zero-service graph to routing and controller tests.

    The authored network admits no positive sub-quantum capacity, and an
    authored zero disables its direction. These tests exercise the lower-level
    distinction between service availability and routing eligibility.
    """
    compile_columns = preparation._compile_columns

    def compile_eligible(columns, q, *args, **kwargs):
        topology = compile_columns(columns, q, *args, **kwargs)
        assert any(value == 0 for value in columns.network.link_capacity.ravel())
        allowed = topology.graph.eligibility(
            excluded_nodes=tuple(
                topology._native_nodes[n] for n in columns.excluded_nodes
            ),
            excluded_edges=topology.link_edges[list(columns.excluded_links)].ravel(),
        )
        return replace(topology, disabled=allowed)

    monkeypatch.setattr(preparation, "_compile_columns", compile_eligible)
