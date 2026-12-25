"""dev/generate_api_docs.py: Markdown normalization, and a page of exactly the public API."""

import importlib.util
import re
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "generate_api_docs",
    Path(__file__).resolve().parents[2] / "dev" / "generate_api_docs.py",
)
assert _SPEC is not None and _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
normalize = _MODULE._normalize_markdown_lists


def test_emphasis_spaces_are_removed_keeping_the_text() -> None:
    assert normalize("a ** bold ** b") == "a **bold** b"
    assert normalize("a * it * b") == "a *it* b"
    assert normalize("a __ u __ b") == "a __u__ b"


def test_fenced_code_is_left_unchanged() -> None:
    text = "```\nx = a ** b ** c\n* not a bullet\n```"
    assert normalize(text) == text


def test_code_spans_are_left_unchanged() -> None:
    assert normalize("keep `a ** b ** c` span") == "keep `a ** b ** c` span"


def test_blank_lines_inside_fenced_code_are_kept() -> None:
    text = "```\na = 1\n\n\nb = 2\n```"
    assert normalize(text) == text


def test_list_outside_code_gets_surrounding_blank_lines() -> None:
    assert (
        normalize("Intro:\n- one\n- two\nAfter.") == "Intro:\n\n- one\n- two\n\nAfter."
    )


def test_wrapped_list_items_stay_whole() -> None:
    text = "Intro:\n\n- one\n  goes on\n- two\n  goes on\n\nAfter."
    assert normalize(text) == text


def test_public_record_help_shows_plain_types():
    import dataclasses
    import inspect

    import ngraph

    # The page documents public records only.
    records = [
        kind
        for kind in (getattr(ngraph, name) for name in ngraph.__all__)
        if isinstance(kind, type)
        and dataclasses.is_dataclass(kind)
        and kind.__module__ == "ngraph.results"
    ]
    assert records
    for kind in records:
        types = [str(inspect.signature(kind))]
        types.extend(str(field.type) for field in dataclasses.fields(kind))
        assert all(
            "Annotated" not in text and "null_when" not in text for text in types
        ), kind.__name__


# Public modules used by the generator control.
PUBLIC = (
    "ngraph",
    "ngraph.frontend",
    "ngraph.logging",
)
PAGE = Path(__file__).resolve().parents[2] / "docs/reference/api-full.md"


def _entry_text(page: str, path: str) -> str:
    match = re.search(
        rf"^### {re.escape(path)}\n(.*?)(?=^### |^## |\Z)",
        page,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert match, path
    return match[1]


def test_shared_types_and_read_only_properties_use_the_public_reference():
    page = PAGE.read_text()
    assert "netlab_model.Request" in _entry_text(page, "ngraph.frontend.run")
    assert "netlab_model.Result" in _entry_text(page, "ngraph.frontend.run")
    assert "netlab_model._" not in page
    forwarding = _entry_text(page, "ngraph.Forwarding")
    assert "`programs`" in forwarding and "`rows`" in forwarding
    assert "bound_exceeded" in _entry_text(page, "ngraph.TunnelFlow")
    assert "offer_range" in _entry_text(page, "ngraph.MaxScaleAnalysis")
    assert "bound" in _entry_text(page, "ngraph.MaxScaleAnalysis")
    for internal in ("Prepared", "Roster", "TableReport", "UnitsReport", "Network"):
        assert not re.search(rf"^### ngraph\.{internal}$", page, re.MULTILINE)


@pytest.mark.parametrize(
    "definition,wrapped",
    [("Literal[\n 'a', 'b'\n]", False), ("(A\n | B)", False), ("A\n    | B", True)],
)
def test_alias_parentheses_are_added_only_for_an_invalid_expression(
    monkeypatch, definition, wrapped
):
    import ast

    monkeypatch.setattr(
        _MODULE.inspect,
        "getsource",
        lambda module: 'Alias = (A | B)\n"A public alias."\n',
    )
    monkeypatch.setattr(
        _MODULE.ast, "get_source_segment", lambda source, node: definition
    )
    actual, doc = _MODULE._defined_value("ngraph.results", "Alias")
    assert actual == (f"({definition})" if wrapped else definition)
    assert doc == "A public alias."
    ast.parse(actual, mode="eval")


def test_the_generator_renders_a_synthetic_public_callable(monkeypatch):
    import sys
    import types

    throwaway = types.ModuleType("ngraph_throwaway")

    def planted_public(value: int) -> int:
        """A public name of a throwaway module."""
        return value

    planted_public.__module__ = "ngraph_throwaway"
    throwaway.planted_public = planted_public
    throwaway.__all__ = ["planted_public"]
    monkeypatch.setitem(sys.modules, "ngraph_throwaway", throwaway)
    modules = (*PUBLIC, "ngraph_throwaway")
    # The generator reads __all__, so it writes that entry.
    generated = _MODULE.generate_api_documentation(modules=modules)
    assert "`planted_public(value: int) -> int`" in generated


def test_the_generator_renders_a_bare_record(monkeypatch):
    import dataclasses
    import sys
    import types

    # The generator renders a public class without a docstring as undocumented.
    throwaway = types.ModuleType("ngraph_throwaway")

    @dataclasses.dataclass(frozen=True)
    class Bare:
        value: int

    Bare.__module__ = "ngraph_throwaway"
    throwaway.Bare = Bare
    throwaway.__all__ = ["Bare"]
    monkeypatch.setitem(sys.modules, "ngraph_throwaway", throwaway)
    generated = _MODULE.generate_api_documentation(modules=("ngraph_throwaway",))
    assert "### ngraph_throwaway.Bare" in generated
    assert "value" in generated


GUIDE = PAGE.parent / "api.md"
SPAN = re.compile(
    r"(\[?)`((?:ngraph\.(?:frontend|model|profiling|logging)\.)?([A-Za-z_]\w*))(?:[.(][^`]*)?`(\]\(api-full\.md#([\w-]+)\))?"
)


def _guide_links(guide: str, entries: dict[str, str]) -> list:
    """Actual guide links whose anchor does not match their public entry."""
    prose = re.sub(r"```.*?```", "", guide, flags=re.DOTALL)
    wrong = []
    for match in SPAN.finditer(prose):
        name = match[3]
        if name not in entries or "->" in match[0]:
            continue
        if match[4]:
            if match[5] != entries[name]:
                wrong.append((name, match[5]))
    return wrong


def _anchors() -> dict[str, str]:
    """Each public name with one entry, and the anchor of that entry's heading."""
    from collections import Counter

    entries = [entry for _, part in _MODULE.public_entries() for entry in part]
    counts = Counter(entry["name"] for entry in entries)
    return {
        entry["name"]: re.sub(r"[^\w\- ]", "", entry["paths"][0].lower())
        for entry in entries
        if counts[entry["name"]] == 1
    }


def test_the_guide_links_resolve_to_their_entries():
    wrong = _guide_links(GUIDE.read_text(), _anchors())
    assert wrong == []


def test_the_guide_link_check_fails_on_a_misdirected_name():
    anchors = _anchors()
    guide = GUIDE.read_text()
    configured = (
        guide
        + "\nThe [`DirectedLink`](api-full.md#"
        + anchors["DirectedLink"]
        + ") entry.\n"
    )
    assert _guide_links(configured, anchors) == []
    before, after = configured.rsplit(
        "(api-full.md#" + anchors["DirectedLink"] + ")", 1
    )
    misdirected = before + "(api-full.md#ngraphprepare)" + after
    assert _guide_links(misdirected, anchors) == [("DirectedLink", "ngraphprepare")]
