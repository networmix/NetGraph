"""Check model fields and answer composition through the public API."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from netlab_model import (
    Absent,
    Answer,
    BoundRefused,
    BoundTable,
    Index,
    InstalledBefore,
    MissingInput,
    Model,
    Place,
    Refusal,
    Refused,
    State,
    Table,
    ask,
    attach,
    build_model,
    build_results,
    cause_labels,
    forwarding_records,
    load_model,
    model_cost,
    read_model,
    save_model,
    select,
    view_digest,
    write_model,
)
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from ngraph import Outputs, frontend
from tests.prepared import physical_statistics, prepare_request

_DATA = Path(__file__).parent / "fixtures"
_LocatedPath = tuple[str, int, int, str]


def case_parameters(subject: str) -> list[Any]:
    cases = cast(
        list[dict[str, Any]],
        yaml.safe_load((_DATA / f"cases-{subject}.yaml").read_text())["cases"],
    )
    return [pytest.param(case, id=case["id"]) for case in cases]


def _same_places(
    actual: list[_LocatedPath] | tuple[_LocatedPath, ...],
    expected: list[set[_LocatedPath]],
    *,
    distinct_marks: bool = False,
) -> bool:
    observed = set(actual)
    if not observed <= set().union(*expected):
        return False
    if not distinct_marks:
        return all(observed & marks for marks in expected)
    return all(
        len(observed & marks) == count
        for marks, count in Counter(map(frozenset, expected)).items()
    )


def _key_path(path: tuple[str | Index, ...]) -> str:
    return "/".join(
        f"[{step.position}]" if isinstance(step, Index) else str(step) for step in path
    )


def _yaml_marks(raw: str) -> dict[str, set[tuple[int, int]]]:
    """Index source marks directly from the YAML syntax, before product validation."""
    result: dict[str, set[tuple[int, int]]] = {}

    def mark(node: Node, paths: tuple[str, ...]) -> None:
        for path in paths:
            result.setdefault(path, set()).add(
                (node.start_mark.line + 1, node.start_mark.column + 1)
            )
        if isinstance(node, MappingNode):
            for key, child in node.value:
                assert isinstance(key, ScalarNode)
                steps = key.value.split(".")
                spellings = dict.fromkeys(
                    (
                        key.value,
                        *("/".join(steps[:i]) for i in range(1, len(steps) + 1)),
                    )
                )
                mark(
                    child,
                    tuple(
                        f"{path}/{step}".lstrip("/")
                        for path in paths
                        for step in spellings
                    ),
                )
        elif isinstance(node, SequenceNode):
            for i, child in enumerate(node.value):
                mark(child, tuple(f"{path}/[{i}]".lstrip("/") for path in paths))

    if root := yaml.compose(raw):
        mark(root, ("",))
    return result


def _document(text: str) -> dict[str, object]:
    return cast(dict[str, object], yaml.safe_load(text))


def _reverse_rules(text: str) -> tuple[str, int]:
    if "rules" not in text:
        return text, 0
    root = yaml.compose(text)
    if isinstance(root, MappingNode):
        for key, node in root.value:
            if (
                isinstance(key, ScalarNode)
                and key.value == "rules"
                and isinstance(node, SequenceNode)
            ):
                if len(node.value) > 1:
                    node.value.reverse()
                    return yaml.serialize(root), len(node.value)  # pyright: ignore[reportUnknownMemberType]
    return text, 0


@dataclass(frozen=True)
class _Texts:
    docs: tuple[str, ...]
    order: tuple[int, ...]
    directory: Path
    reversed_rules: int = 0
    result_docs: int = 0

    def file(self, index: int) -> Path:
        return self.directory / ("doc1.yaml" if index == 0 else f"lib{index}.yaml")

    def source(self, index: int, route: str) -> str:
        return (
            str(self.file(index))
            if route != "records"
            else f"<records#{self.order.index(index) + 1}>"
        )

    def located(self, named: str, route: str) -> set[_LocatedPath]:
        number, path = named.split(":", maxsplit=1)
        if number.startswith("res"):
            ordinal = int(number.removeprefix("res"))
            assert 1 <= ordinal <= self.result_docs
            return {(f"<results#{ordinal}>", 0, 0, path)}
        index = (
            int(number.removeprefix("lib"))
            if number.startswith("lib")
            else int(number) - 1
        )
        if index == 0 and self.reversed_rules and path.startswith("rules/["):
            item, end, rest = path.removeprefix("rules/[").partition("]")
            assert end
            path = f"rules/[{self.reversed_rules - int(item) - 1}]{rest}"
        marks = {(0, 0)}
        if route != "records":
            candidates = _yaml_marks(self.docs[index])
            marks = candidates.get(path, set())
            if not marks:
                # A synthesized map can take the mark of a written child.
                marks = {
                    mark
                    for key, values in candidates.items()
                    if key.startswith(path + "/")
                    for mark in values
                }
            assert marks, (named, path)
        return {
            (self.source(index, route), line, column, path) for line, column in marks
        }

    def run(self, route: str) -> Model:
        if route == "stored":
            return self.reload(self.run("files"))
        if route == "files":
            self.directory.mkdir(parents=True, exist_ok=True)
            for index in self.order:
                self.file(index).write_text(self.docs[index], encoding="utf-8")
            return read_model(
                self.file(0), libraries=[self.file(index) for index in self.order[1:]]
            )
        documents = [_document(self.docs[index]) for index in self.order]
        return build_model(documents[0], libraries=documents[1:])

    def reload(self, model: Model) -> Model:
        path = self.directory / "model.stored"
        save_model(model, path)
        return load_model(path)

    def check_refusals(
        self, error: Refused, specs: list[dict[str, Any]], route: str
    ) -> None:
        order = {
            self.source(index, route): position
            for position, index in enumerate(self.order)
        }
        order.update(
            {
                f"<results#{i}>": len(self.order) + i
                for i in range(1, self.result_docs + 1)
            }
        )

        def place_order(
            place: Place,
        ) -> tuple[int, int, int, tuple[tuple[int, int | float | str], ...]]:
            path = tuple(
                (2, step.position)
                if isinstance(step, Index)
                else (1, step)
                if isinstance(step, str)
                else (0, step)
                for step in place.key_path
            )
            return order[place.source], place.line, place.column, path

        def signature(refusal: Refusal) -> tuple[object, ...]:
            first = place_order(refusal.places[0])[:3] if refusal.places else ()
            return (
                first,
                refusal.rule,
                tuple(map(place_order, refusal.places[1:])),
                refusal.message,
            )

        def observed(
            refusal: Refusal,
        ) -> tuple[str, tuple[_LocatedPath, ...], tuple[str, ...]]:
            return (
                refusal.rule,
                tuple(
                    (place.source, place.line, place.column, _key_path(place.key_path))
                    for place in refusal.places
                ),
                refusal.elements,
            )

        actual = list(error.refusals)
        summary = [observed(issue) for issue in actual]
        assert actual == sorted(actual, key=signature), summary
        for issue in actual:
            assert issue.places == tuple(sorted(issue.places, key=place_order)), summary
        for spec in sorted(specs, key=lambda item: "elements" not in item):
            places = [self.located(located, route) for located in spec["at"]]
            for index, issue in enumerate(actual):
                rule, sites, elements = observed(issue)
                if rule != spec["rule"] or not _same_places(
                    sites, places, distinct_marks=route != "records"
                ):
                    continue
                if "elements" in spec and elements != tuple(spec["elements"]):
                    continue
                actual.pop(index)
                break
            else:
                raise AssertionError(f"expected {spec}; received {summary}") from error
        assert not actual, f"extra refusals: {[observed(issue) for issue in actual]}"


def _typed(value: Any) -> object:
    if isinstance(value, Mapping):
        leaves = cast(Mapping[object, object], value)
        return {(type(key), key): _typed(child) for key, child in leaves.items()}
    if isinstance(value, (tuple, list)):
        return tuple(_typed(child) for child in cast(list[object], value))
    if isinstance(value, Absent):
        return "absent" if isinstance(value, Absent) else "unknown"
    if isinstance(value, float):
        return False, Fraction(str(value))
    return (type(value) is bool, value)


def _row(model: Model, table: Table, address: str, ends: list[str] | None) -> int:
    if ends is None:
        rows = table.rows([address])
    else:
        assert table is model.links
        left, right = ends
        rows = model.links.link_rows([(address, left, right)])
    assert len(rows) == 1, (table.kind, address, table.address(rows))
    return int(rows[0])


def _written_model(
    model: Model, directory: Path, spec: dict[str, Any] | None = None
) -> Model:
    text = write_model(model)
    if spec is not None and (stated := spec.get("at")):
        value = _written_value(_document(text), tuple(stated["path"]))
        assert _typed(value) == _typed(stated["value"]), (value, stated)
    assert spec is None or spec["reread"] == "equal"
    directory.mkdir(parents=True, exist_ok=True)
    file = directory / "written.yaml"
    file.write_text(text, encoding="utf-8")
    reread = read_model(file)
    assert reread == model
    return reread


def _candidate_records(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _candidate_records(item)
            for key, item in cast(Mapping[Any, Any], value).items()
        }
    if isinstance(value, tuple):
        return [_candidate_records(item) for item in cast(tuple[Any, ...], value)]
    return value


def _add_records(
    document: dict[str, Any], added: dict[str, Any], *, root: bool = True
) -> None:
    for key, value in added.items():
        if key not in document:
            document[key] = value
            continue
        prior = document[key]
        assert isinstance(prior, dict) and isinstance(value, dict), key
        existing, additions = cast(dict[str, Any], prior), cast(dict[str, Any], value)
        if root and key in {"network", "routing", "plan"}:
            _add_records(existing, additions, root=False)
        else:
            assert existing.keys().isdisjoint(additions), key
            existing.update(additions)


def _written_value(value: Any, path: tuple[object, ...]) -> Any:
    if not path:
        return value
    key = path[0]
    if isinstance(value, list):
        assert isinstance(key, int)
        return _written_value(value[key], path[1:])
    for length in range(1, len(path) + 1):
        spelling = key if length == 1 else ".".join(map(str, path[:length]))
        if spelling in value:
            try:
                return _written_value(value[spelling], path[length:])
            except KeyError:
                continue
    raise KeyError(path)


def _assert_targets(
    model: Model,
    kind: str,
    rows: Sequence[int],
    expected: list[Any],
    *,
    ordered: bool = False,
) -> None:
    if expected and isinstance(expected[0], list):
        assert kind == "links"
        member, left, right = (
            cast(list[str], model.links.column(name).decode(rows))
            for name in ("member", "end_a", "end_b")
        )
        actual = [
            (name, *sorted((a, b)))
            for name, a, b in zip(member, left, right, strict=True)
        ]
        wanted = [(name, *sorted((a, b))) for name, a, b in expected]
        assert actual == wanted if ordered else sorted(actual) == sorted(wanted), (
            actual,
            wanted,
        )
    else:
        actual = model.tables()[kind].address(rows)
        assert actual == expected, (actual, expected)


def _assert_studies(
    model: Model, studies: Sequence[Any], expected: Sequence[dict[str, Any]]
) -> None:
    for study, spec in zip(studies, expected, strict=True):
        assert study.name == spec["name"]
        if "kind" in spec:
            assert study.kind == spec["kind"]
        if "cases" not in spec:
            continue
        cases = study.cases
        assert cases is not None
        assert len(cases.nodes.state) == len(cases.links.state) == len(spec["cases"])
        for row, wanted in enumerate(spec["cases"]):
            for kind in ("nodes", "links"):
                if kind in wanted:
                    rows = getattr(cases, kind).targets_at(row)
                    _assert_targets(model, kind, rows, wanted[kind], ordered=True)
            if "circuits" in wanted:
                actual = [
                    {
                        "link": model.links.address([link])[0],
                        "carrier": model.physical.address([carrier])[0],
                        "down": int(count),
                    }
                    for link, carrier, count in cases.circuits[row]
                ]
                assert actual == wanted["circuits"]
            if "chance" in wanted:
                assert cases.chances[row] == Fraction(str(wanted["chance"]))
            if "occurrences" in wanted:
                assert cases.occurrences[row] == wanted["occurrences"]
            if "causes" in wanted:
                assert _typed(cause_labels(model, cases.causes[row])) == _typed(
                    wanted["causes"]
                )
            if "trace" in wanted:
                trace = cases.traces[row]
                if trace is not None:
                    trace = (*trace[:2], cause_labels(model, trace[2]))
                assert _typed(trace) == _typed(wanted["trace"])


def _assert_reports(
    reports: Sequence[Refusal], spec: list[dict[str, Any]], texts: _Texts, route: str
) -> None:
    remaining = list(reports)
    for report in spec:
        sites = [texts.located(site, route) for site in report.get("at", ())]
        for index, observed in enumerate(remaining):
            places = [
                (p.source, p.line, p.column, _key_path(p.key_path))
                for p in observed.places
            ]
            if observed.rule == report["rule"] and (
                "at" not in report or _same_places(places, sites)
            ):
                if "elements" in report:
                    assert observed.elements == tuple(report["elements"])
                if "message" in report:
                    assert observed.message == report["message"]
                remaining.pop(index)
                break
        else:
            raise AssertionError(f"expected {report}; remaining reports: {remaining}")
    assert not remaining, remaining


def _assert_table(
    model: Model, table: BoundTable, spec: dict[str, Any], texts: _Texts, route: str
) -> None:
    for name in (
        "name",
        "view",
        "digest",
        "producer",
        "fingerprint",
        "answers",
        "state",
    ):
        if name in spec:
            assert getattr(table, name) == spec[name], (name, getattr(table, name))
    if "failed_nodes" in spec:
        assert model.nodes.address(table.failed_nodes) == spec["failed_nodes"]
    if "failed_links" in spec:
        _assert_targets(
            model, "links", table.failed_links, spec["failed_links"], ordered=True
        )
    if "keys" in spec:
        actual: list[list[object]] = []
        for key, wanted in zip(table.keys, spec["keys"], strict=True):
            if key.action == "next_hops":
                target: object = [_link_name(model, link) for link in key.hops]
            elif key.action == "hand_to":
                assert key.hand_to is not None
                target = model.domains.address([key.hand_to])[0]
            else:
                target = []
            actual.append(
                [
                    model.nodes.address([key.node])[0],
                    model.domains.address([key.domain])[0],
                    model.nodes.address([key.destination])[0],
                    key.row,
                    key.action,
                    target,
                ]
            )
            if len(wanted) == 7:
                actual[-1].append(
                    [
                        [
                            model.nodes.address([node])[0],
                            model.domains.address([domain])[0],
                        ]
                        for node, domain in key.onward
                    ]
                )
        assert actual == spec["keys"], actual
    if "reports" in spec:
        _assert_reports(table.reports, spec["reports"], texts, route)


def _link_name(model: Model, row: int) -> str | list[str]:
    member = model.links.address([row])[0]
    if len(model.links.rows([member])) == 1:
        return member
    left = cast(str, model.links.column("end_a").value_at(row))
    right = cast(str, model.links.column("end_b").value_at(row))
    return [member, left, right]


def _given_answer(model: Model, question: str, supplied: object) -> Answer:
    # Use a hand-computed scale and the model's provenance to check
    # the dependent placement independently of the scale search.
    if supplied is not None:
        fit = ask(model, question)
        assert fit.type == "max_scale"
        return Answer(
            question,
            fit.network.units.rate,
            Fraction(1),
            (),
            None,
            (),
            scalar=Fraction(str(supplied)),
            request=fit,
            view_digest=view_digest(model),
            document_digest="sha256:" + sha256(write_model(model).encode()).hexdigest(),
        )
    request = ask(model, question)
    return attach(model, request, frontend.run(request))


def _pairs_observation(
    model: Model, spec: dict[str, Any], texts: _Texts, route: str
) -> None:
    given: dict[str, Answer] = {}
    for question in spec.get("given", ()):
        supplied = spec.get("given_scalar", {}).get(question)
        given[question] = _given_answer(model, question, supplied)
    request = ask(model, spec["question"], answers=given or None)
    q = None if spec.get("q") is None else Fraction(str(spec["q"]))

    def read(name: str) -> Any:
        pairs = cast(Any, request).pairs
        method = getattr(pairs, name)
        return method() if q is None else method(q)

    if "not_specified" in spec:
        with pytest.raises(Refused) as error:
            read("units")
        expected = spec["not_specified"]
        assert error.value.refusals[0].rule == expected["reason"]
        if "elements" in expected:
            assert error.value.refusals[0].elements == tuple(expected["elements"]), (
                error.value.refusals[0].elements
            )
        return
    if "missing_input" in spec:
        with pytest.raises(MissingInput) as missing:
            read("units")
        assert list(missing.value.names) == spec["missing_input"], missing.value.names
        return
    if "refused" in spec:
        with pytest.raises(Refused) as refused:
            read("units")
        texts.check_refusals(refused.value, spec["refused"], route)
        return
    pairs = cast(Any, request).pairs
    units = read("units")
    if "pairs" in spec:
        actual = [
            {
                "demand": model.demands.address([int(demand)])[0],
                "source": model.nodes.address([int(source)])[0],
                "target": model.nodes.address([int(target)])[0],
                "branch": list(branch),
                "units": int(unit),
            }
            for demand, source, target, branch, unit in zip(
                pairs.demand,
                pairs.source,
                pairs.target,
                pairs.branch,
                units,
                strict=True,
            )
        ]
        assert _typed(actual) == _typed(spec["pairs"]), actual
    if "demands" in spec:
        addresses = list(model.demands.address(request.demands.rows))
        demand_units, discarded = read("demand_units"), read("discarded")
        for address, wanted in spec["demands"].items():
            row = addresses.index(address)
            observed = {
                "units": int(demand_units[row]),
                "discarded": int(discarded[row]),
                "reason": pairs.reasons[row],
            }
            assert observed == wanted, (address, observed)


def _digest_observation(
    model: Model, spec: dict[str, Any], texts: _Texts, route: str
) -> None:
    if "not_specified" in spec:
        expected = spec["not_specified"]
        with pytest.raises(Refused) as error:
            view_digest(model)
        (issue,) = error.value.refusals
        assert issue.rule == expected["reason"]
        actual = [
            (p.source, p.line, p.column, _key_path(p.key_path)) for p in issue.places
        ]
        sites = [texts.located(site, route) for site in expected.get("at", ())]
        assert _same_places(actual, sites, distinct_marks=route != "records"), (
            actual,
            sites,
        )
    elif "value" in spec:
        actual = view_digest(model)
        assert actual == spec["value"], (actual, spec["value"])
    else:
        other = tuple(cast(list[str], spec["texts"]))
        alternative = _Texts(other, tuple(range(len(other))), texts.directory / "other")
        assert (view_digest(model) == view_digest(alternative.run(route))) is spec[
            "equal"
        ]


def _observation(
    model: Model,
    operation: str,
    spec: Any,
    texts: _Texts,
    route: str,
    *,
    ordered: bool = False,
) -> None:
    offered = spec.get("results", ()) if operation in {"ask", "answer"} else ()
    if offered:
        texts = replace(texts, result_docs=len(offered))
    if operation == "digest":
        _digest_observation(model, spec, texts, route)
        return
    tables = model.tables()
    if operation in ("graph", "stats", "model_cost"):
        if operation == "model_cost":
            observed = model_cost(model)
        else:
            prepared = prepare_request(ask(model, "probe"))
            if operation == "stats":
                observed = physical_statistics(prepared.network)
            else:
                observed = {
                    "node_count": len(prepared.network.node_names),
                    "edge_count": len(prepared.network.link_source),
                }
        for name, value in spec.items():
            actual = (
                observed[name]
                if isinstance(observed, dict)
                else getattr(observed, name)
            )
            assert _typed(actual) == _typed(value), actual
        return
    if operation == "reports":
        _assert_reports(model.reports, spec, texts, route)
        return
    if operation == "ask":
        target = (
            {"requirements": spec["requirement"]}
            if "requirement" in spec
            else spec["question"]
        )

        def request_for_case() -> Any:
            return ask(
                model,
                target,
                results=tuple(build_results(_document(text)) for text in offered),
            )

        if "missing_input" in spec:
            with pytest.raises(MissingInput) as missing:
                request_for_case()
            assert list(missing.value.names) == spec["missing_input"], (
                missing.value.names
            )
            return
        if "not_specified" in spec:
            with pytest.raises(Refused) as error:
                request_for_case()
            expected = spec["not_specified"]
            assert error.value.refusals[0].rule == expected["reason"]
            if "elements" in expected:
                assert error.value.refusals[0].elements == tuple(
                    expected["elements"]
                ), error.value.refusals[0].elements
        elif "refused" in spec:
            with pytest.raises(Refused) as refused:
                request_for_case()
            texts.check_refusals(refused.value, spec["refused"], route)
        else:
            request = request_for_case()
            assert request.model is model
            outcome = spec["request"]
            if "demands" in outcome:
                assert model.demands.address(request.demands.rows) == outcome["demands"]
            if "studies" in outcome:
                _assert_studies(model, request.studies, outcome["studies"])
            if "nodes_out" in outcome:
                assert (
                    model.nodes.address(request.network.node_disabled.nonzero()[0])
                    == outcome["nodes_out"]
                )
            if "links_out" in outcome:
                rows = request.network.link_rows[request.network.disabled]
                _assert_targets(
                    model, "links", rows, outcome["links_out"], ordered=True
                )
            if "solver" in outcome:
                assert request.solver == outcome["solver"], request.solver
            if "table" in outcome:
                assert isinstance(request.forwarding, InstalledBefore)
                assert isinstance(request.forwarding.table, BoundTable)
                _assert_table(
                    model, request.forwarding.table, outcome["table"], texts, route
                )
        return
    if operation == "quantum":
        assert prepare_request(ask(model, spec["question"])).q == Fraction(
            str(spec["q"])
        )
        return
    if operation == "pairs":
        _pairs_observation(model, spec, texts, route)
        return
    if operation == "answer":
        given: dict[str, Answer] = {}
        for question in spec.get("given", ()):
            supplied = spec.get("given_scalar", {}).get(question)
            given[question] = _given_answer(model, question, supplied)
        target = (
            {"requirements": spec["requirement"]}
            if "requirement" in spec
            else spec["question"]
        )
        request = ask(
            model,
            target,
            answers=given or None,
            results=tuple(build_results(_document(text)) for text in offered),
        )

        def run() -> Any:
            return frontend.run(
                request,
                outputs=Outputs(
                    **spec.get("outputs", {"loads": True} if "loaded" in spec else {})
                ),
                workers=spec.get("workers"),
            )

        if "missing_input" in spec:
            with pytest.raises(MissingInput) as missing:
                run()
            assert list(missing.value.names) == spec["missing_input"]
            return
        if "not_specified" in spec:
            with pytest.raises(Refused) as error:
                run()
            expected = spec["not_specified"]
            assert error.value.refusals[0].rule == expected["reason"]
            if "elements" in expected:
                assert error.value.refusals[0].elements == tuple(expected["elements"])
            return
        if "refused" in spec:
            with pytest.raises(Refused) as error:
                run()
            texts.check_refusals(error.value, spec["refused"], route)
            return
        if spec.get("verdict") == "not_established":
            with pytest.raises(BoundRefused) as refused:
                attach(model, request, run())
            assert refused.value.studies
            assert all(
                issue.rule in ("engine-refused", "missing-rule")
                for issue in refused.value.refusals
            )
            if "refusal_case" in spec:
                assert any(
                    f", case {spec['refusal_case']}:" in issue.message
                    for issue in refused.value.refusals
                )
            if "refusal_sibling" in spec:
                sibling = spec["refusal_sibling"]
                (study,) = refused.value.studies
                assert study.failure(sibling["case"]) is None
                for field, counts in sibling["amounts"].items():
                    assert study.value(field, sibling["case"]) == counts
            return
        answer = attach(model, request, run())
        for field in ("producer", "table"):
            if field in spec:
                assert getattr(answer, field) == spec[field]
        if "reports" in spec:
            _assert_reports(answer.reports, spec["reports"], texts, route)
        if "verdict" in spec:
            assert answer.verdict == spec["verdict"]
        if "violation_case" in spec:
            assert spec["violation_case"] in {
                violation.case for violation in answer.violating
            }
            for violation in answer.violating:
                assert violation.value > violation.limit
        if "violating" in spec:
            actual = [
                (
                    row.study,
                    row.case,
                    row.bound,
                    row.key,
                    row.edge,
                    row.value,
                    row.limit,
                )
                for row in answer.violating
            ]
            expected = [
                (
                    row["study"],
                    row["case"],
                    row["bound"],
                    row.get("key"),
                    None if (edge := row.get("edge")) is None else tuple(edge),
                    Fraction(str(row["value"])),
                    Fraction(str(row["limit"])),
                )
                for row in spec["violating"]
            ]
            assert actual == expected, actual

        if "q" in spec:
            assert answer.q == Fraction(str(spec["q"]))
        if "rate_unit" in spec:
            assert answer.rate_unit == spec["rate_unit"]
        if "scalar" in spec:
            scalar = answer.scalar
            expected = spec["scalar"]
            assert scalar == (None if expected is None else Fraction(str(expected)))
        if "native" in spec:
            native = answer.native
            if request.cost is not None:
                assert native is None
                native = request.cost
            for name, value in spec["native"].items():
                assert _typed(getattr(native, name)) == _typed(value)
        if (
            not {"demands", "leaves", "discards", "flows", "status", "loaded"}
            & spec.keys()
        ):
            return
        study_name = spec.get("study")
        study = (
            answer.studies[0]
            if study_name is None
            else next(s for s in answer.studies if s.name == study_name)
        )
        case = spec.get("case", 0)
        if "status" in spec:
            assert (study.failure(case) is not None) == (spec["status"] == "failed")
        if "loaded" in spec:
            actual = [
                [
                    _link_name(model, wire),
                    model.nodes.address([node])[0],
                    loads,
                    capacity,
                ]
                for wire, node, loads, capacity in study.loaded(case)
            ]
            expected = [
                [wire, node, Fraction(str(loads)), Fraction(str(capacity))]
                for wire, node, loads, capacity in spec["loaded"]
            ]
            assert actual == expected, actual
        if "flows" in spec:
            for pair, flow, wanted in zip(
                study.pairs,
                study.value("flow", case),
                spec["flows"],
                strict=True,
            ):
                source, target = pair
                assert list(source) == wanted["source"]
                assert list(target) == wanted["target"]
                assert flow == Fraction(str(wanted["flow"]))
        addresses = list(model.demands.address(request.demands.rows))
        for address, amounts in spec.get("demands", {}).items():
            row = addresses.index(address)
            for name, amount in amounts.items():
                value = study.value("offered" if name == "asked" else name, case)[row]
                assert value == Fraction(str(amount)), (address, name, value, amount)
        if "leaves" in spec:
            # A leaf is named by its demand's address and its expansion.
            leaves = {
                f"{addresses[leaf.demand]}[{leaf.expansion}]": (i, leaf)
                for i, leaf in enumerate(study.leaves)
            }
            for name, wanted in spec["leaves"].items():
                i, leaf = leaves[name]
                assert model.nodes.address(leaf.source) == wanted["source"], leaf
                for field, amount in wanted.items():
                    if field != "source":
                        value = study.leaf_value(field, case)[i]
                        assert value == Fraction(str(amount)), (name, field, value)
        for address, account in spec.get("discards", {}).items():
            row = addresses.index(address)
            for name in ("declared", "resolved", "discarded"):
                if name in account:
                    value = cast(Any, study).account(name)[row]
                    assert value == Fraction(str(account[name])), (
                        address,
                        name,
                        value,
                        account[name],
                    )
            reason = cast(Any, study).discard_reasons[row]
            assert reason == account.get("reason"), (
                address,
                reason,
                account.get("reason"),
            )
        return
    if operation == "records":
        request = ask(model, spec["question"])
        answer = attach(model, request, frontend.run(request))
        if "q" in spec:
            assert answer.q == Fraction(str(spec["q"]))
        names = {(study, case): name for study, case, name in spec["names"]}
        if "missing_input" in spec:
            with pytest.raises(MissingInput) as missing:
                forwarding_records(answer, names, producer=spec["producer"])
            assert list(missing.value.names) == spec["missing_input"]
        else:
            written = forwarding_records(answer, names, producer=spec["producer"])
            assert _typed(written) == _typed(spec["document"])
        return
    if operation == "eq":
        other = tuple(cast(list[str], spec["texts"]))
        opposite = _Texts(other, tuple(range(len(other))), texts.directory / "other")
        other_model = opposite.run(route)
        assert (model == other_model) is spec["equal"]
        return
    if operation == "write":
        if "refused" in spec:
            with pytest.raises(Refused) as error:
                write_model(model)
            texts.check_refusals(error.value, spec["refused"], route)
        else:
            _written_model(model, texts.directory, spec)
        return
    if operation == "reread_add":
        reread = _written_model(model, texts.directory / "added")
        document = _document(write_model(reread))
        _add_records(
            document, _candidate_records(reread.plan.candidate(spec["candidate"]))
        )
        added = build_model(document)
        for observation in spec["expect"]:
            ((name, parameters),) = observation.items()
            _observation(added, name, parameters, texts, route)
        return
    if operation == "select":
        selected = select(model, spec["selection"])
        _assert_targets(model, selected.kind, selected.rows, spec["addresses"])
        if "reports" in spec:
            _assert_reports(selected.reports, spec["reports"], texts, route)
        return
    if operation == "links":
        rows = model.links.rows([spec["member"]])
        left = cast(list[str], model.links.column("end_a").decode(rows))
        right = cast(list[str], model.links.column("end_b").decode(rows))
        assert len(rows) == len(spec["ends"])
        assert sorted(
            tuple(sorted(pair)) for pair in zip(left, right, strict=True)
        ) == sorted(tuple(sorted(pair)) for pair in cast(list[list[str]], spec["ends"]))
        return
    if operation == "plan":
        expected = {
            f"{section}/{name}": record
            for section, values in spec.items()
            for name, record in values.items()
        }
        for observed in (model, _written_model(model, texts.directory / "plan-reread")):
            addresses = list(observed.plan.addresses)
            records = observed.plan.column("records").decode(range(len(addresses)))
            assert _typed(dict(zip(addresses, records, strict=True))) == _typed(
                expected
            )
        return
    table = tables[spec.get("table", "domains")]
    if operation == "rows":
        assert list(table.addresses) == spec["addresses"]
        return
    row = _row(model, table, spec["address"], spec.get("ends"))
    if operation == "cell":
        column = table.column(spec["column"])
        if "value" in spec:
            value = column.decode([row])[0]
            assert _typed(value) == _typed(spec["value"]), (value, spec["value"])
        if "state" in spec:
            assert State(column.state[row]).name.lower() == spec["state"]
        if "place" in spec:
            assert int(column.place[row]) >= 0, (spec["column"], spec["place"])
            place = model.place(int(column.place[row]))
            actual = (place.source, place.line, place.column, _key_path(place.key_path))
            assert actual in texts.located(spec["place"], route), actual
    elif operation == "effective":
        effective = table.effective(spec["field"])
        known = effective.value.state[row] == State.STATED
        if "known" in spec:
            assert bool(known) is spec["known"]
        if "value" in spec:
            value = effective.value.decode([row])[0]
            expected = spec["value"]
            if spec.get("known", True):
                assert known
            elif spec["field"] == "ends":
                expected = [Absent() if end is None else end for end in expected]
            assert _typed(value) == _typed(expected), (value, expected)
        if "state" in spec:
            assert spec["state"] == "unknown" and not known
        if "source" in spec:
            origin = int(effective.source[row])
            source = "none"
            if origin >= 0:
                kind = model.kinds[int(effective.source_kind[row])]
                source = tables[kind].address([origin])[0]
            assert source == spec["source"]
        if "places" in spec:
            actual_places: list[_LocatedPath] = []
            for code in effective.places.targets_at(row):
                place = model.place(int(code))
                actual_places.append(
                    (place.source, place.line, place.column, _key_path(place.key_path))
                )
            expected = [texts.located(site, route) for site in spec["places"]]
            assert _same_places(actual_places, expected), (actual_places, expected)
    elif operation == "relation":
        relation = table.relation(spec["name"])
        _assert_targets(
            model,
            relation.target_kind,
            relation.targets_at(row),
            spec["targets"],
            ordered=ordered,
        )
        if "state" in spec:
            assert State(relation.state[row]).name.lower() == spec["state"]
        if "places" in spec:
            code = int(relation.places[row])
            places = () if code < 0 else relation.pool[code]
            actual = [
                (place.source, place.line, place.column, _key_path(place.key_path))
                for item in places
                for place in (model.place(item),)
            ]
            expected = [texts.located(site, route) for site in spec["places"]]
            if ordered:
                assert len(actual) == len(expected) and _same_places(
                    actual, expected, distinct_marks=route != "records"
                ), (actual, expected)
            else:
                assert len(actual) == len(expected) and all(
                    place in options
                    for place, options in zip(actual, expected, strict=True)
                ), (actual, expected)
    elif operation == "prefer":
        column = table.column("routing.prefer")
        assert type(column).__name__ == "PreferColumn"
        begin, end = (int(offset) for offset in column.offsets[row : row + 2])
        values = cast(tuple[str, ...], column.decode([row])[0])
        tokens = [
            {"family" if tag else "domain": value}
            for tag, value in zip(column.kind[begin:end], values, strict=True)
        ]
        assert tokens == spec["tokens"], (tokens, spec["tokens"])
    else:
        raise AssertionError(f"unknown case operation {operation!r}")


_OBSERVATION_KEYS = {
    "answer": "question requirement results missing_input not_specified refused given given_scalar q view "
    "producer table reports verdict violation_case violating refusal_case refusal_sibling rate_unit scalar native demands leaves discards flows status "
    "loaded study case outputs workers",
    "ask": "question requirement results missing_input not_specified refused request",
    "cell": "table address ends column value state place",
    "cost": "question rows native installed apart physical no_price capex power_watts power_watts_max",
    "digest": "text value texts equal not_specified",
    "effective": "table address ends field known value state source places",
    "eq": "texts equal",
    "graph": "node_count edge_count",
    "stats": "link_count max_capacity",
    "model_cost": "capex power power_max",
    "links": "member ends",
    "pairs": "question given given_scalar q not_specified missing_input refused pairs demands",
    "passes": "domain passes",
    "plan": "steps ask",
    "prefer": "address table tokens",
    "quantum": "question q",
    "records": "question q names producer missing_input document",
    "relation": "table address ends name targets state places",
    "reread_add": "candidate expect",
    "rows": "table addresses",
    "select": "selection addresses reports",
    "stored": "save_fails alter refused parse broadcast then",
    "write": "refused reread at",
}

_OBSERVATION_ASSERTIONS = {
    "answer": "missing_input not_specified refused q view producer table reports verdict violating "
    "rate_unit scalar native demands leaves discards flows status loaded",
    "ask": "missing_input not_specified refused request",
    "cell": "value state place",
    "cost": "rows native installed apart physical no_price capex power_watts power_watts_max",
    "effective": "known value state source places",
    "pairs": "not_specified missing_input refused pairs demands",
}


def _expectation_keys(value: object, keys: str, path: str) -> dict[str, Any]:
    assert isinstance(value, dict), f"{path} must be a mapping"
    spec = cast(dict[str, Any], value)
    unknown = spec.keys() - set(keys.split())
    assert not unknown, (
        f"unknown keys in {path}: {', '.join(sorted(map(repr, unknown)))}"
    )
    return spec


def _validate_study_expectations(studies: list[dict[str, Any]], path: str) -> None:
    for study in studies:
        _expectation_keys(study, "name kind cases", path)
        for case in study.get("cases", ()):
            _expectation_keys(
                case,
                "nodes links circuits chance occurrences causes trace",
                f"{path}.cases",
            )


def _validate_report_expectations(reports: list[dict[str, Any]], path: str) -> None:
    assert isinstance(reports, list), path
    for report in reports:
        _expectation_keys(report, "rule at elements message", path)


def _validate_nested_observation(operation: str, spec: dict[str, Any]) -> None:
    if "refused" in spec and operation != "stored":
        for refusal in spec["refused"]:
            _expectation_keys(refusal, "rule at elements", f"{operation}.refused")
    if "not_specified" in spec:
        keys = "reason at" if operation == "digest" else "reason elements"
        _expectation_keys(spec["not_specified"], keys, f"{operation}.not_specified")
    if "reports" in spec:
        _validate_report_expectations(spec["reports"], f"{operation}.reports")
    if operation == "ask" and "request" in spec:
        request = _expectation_keys(
            spec["request"],
            "demands studies nodes_out links_out solver table",
            "ask.request",
        )
        assert request, "ask.request checks nothing"
        _validate_study_expectations(request.get("studies", []), "ask.request.studies")
        if "table" in request:
            table = _expectation_keys(
                request["table"],
                "name view digest producer fingerprint answers state failed_nodes failed_links keys reports",
                "ask.request.table",
            )
            assert table, "ask.request.table checks nothing"
            _validate_report_expectations(
                table.get("reports", []), "ask.request.table.reports"
            )
    elif operation == "answer":
        for flow in spec.get("flows", ()):
            _expectation_keys(flow, "source target flow", "answer.flows")
        for account in spec.get("discards", {}).values():
            _expectation_keys(
                account, "declared resolved discarded reason", "answer.discards"
            )
        for amounts in spec.get("demands", {}).values():
            assert amounts, "answer.demands checks nothing for a demand"
        for name in ("native", "demands", "discards"):
            assert name not in spec or spec[name], f"answer.{name} checks nothing"
    elif operation == "pairs" and "demands" in spec:
        assert spec["demands"], "pairs.demands checks nothing"
    elif operation == "cost":
        for name in ("no_price", "capex", "power_watts", "power_watts_max"):
            if name in spec and isinstance(spec[name], dict):
                keys = (
                    "leaves physical components"
                    if name == "no_price"
                    else "value low unknown"
                )
                expected = _expectation_keys(spec[name], keys, f"cost.{name}")
                assert expected, f"cost.{name} checks nothing"
    elif operation == "write" and "at" in spec:
        where = _expectation_keys(spec["at"], "path value", "write.at")
        assert where.keys() == {"path", "value"}, "write.at needs a path and a value"
    elif operation == "stored" and "alter" in spec:
        alter = _expectation_keys(
            spec["alter"],
            "manifest drop add flip reshape object_dtype object",
            "stored.alter",
        )
        if "object" in alter:
            change = _expectation_keys(
                alter["object"], "class rename field first", "stored.alter.object"
            )
            assert change.keys() in (
                {"class", "rename"},
                {"class", "field", "first"},
            ), change


def _validate_observations(observations: list[dict[str, Any]]) -> None:
    assert observations, "empty expect"
    for observation in observations:
        assert len(observation) == 1, observation
        ((operation, spec),) = observation.items()
        if operation == "read":
            assert spec == "ok" or (
                isinstance(spec, dict)
                and spec.keys() == {"refused"}
                and isinstance(spec["refused"], list)
                and spec["refused"]
            ), f"invalid read expectation: {spec!r}"
            if isinstance(spec, dict):
                _validate_nested_observation("read", cast(dict[str, Any], spec))
                assert len(observations) == 1, "a refused read has no model to observe"
            continue
        if operation == "reports":
            _validate_report_expectations(spec, "reports")
            continue
        assert operation in _OBSERVATION_KEYS, f"unknown case operation {operation!r}"
        spec = _expectation_keys(spec, _OBSERVATION_KEYS[operation], operation)
        if fields := _OBSERVATION_ASSERTIONS.get(operation):
            assert spec.keys() & set(fields.split()), f"{operation} checks nothing"
        _validate_nested_observation(operation, spec)
        if operation == "digest":
            assert spec.keys() in (
                {"text", "value"},
                {"texts", "equal"},
                {"not_specified"},
            ), spec
            if "text" in spec:
                assert (
                    "sha256:" + sha256(spec["text"].encode()).hexdigest()
                    == spec["value"]
                ), spec
        if operation == "reread_add":
            _validate_observations(spec["expect"])
        if operation == "stored" and "then" in spec:
            _validate_observations(spec["then"])


def _routes(texts: _Texts) -> Iterator[tuple[str, Model | Exception]]:
    """Successfully read models are saved and loaded again.

    Refusals at read are checked on the files and the records.
    Damaged archives are the stored cases'.
    """
    files: Model | None = None
    for route in ("files", "records", "stored"):
        try:
            if route == "stored":
                if files is None:
                    continue
                result = texts.reload(files)
            else:
                result = texts.run(route)
        except Exception as error:
            yield route, error
        else:
            if route == "files":
                files = result
            yield route, result


def check_case(case: dict[str, Any], directory: Path, *, ordered: bool = False) -> None:
    _validate_observations(case["expect"])
    reads = [item["read"] for item in case["expect"] if "read" in item]
    assert len(reads) <= 1, reads
    expected = reads[0] if reads else "ok"
    (document,) = cast(list[str], case["docs"])
    libraries = tuple(cast(list[str], case.get("libraries", ())))
    docs = (document, *libraries)
    written = tuple(range(len(docs)))
    failures: list[str] = []
    variants = [(docs, 0)]
    reverse_document, count = _reverse_rules(document)
    if count:
        variants.append(((reverse_document, *libraries), count))
    orders = (
        (written, (0, *reversed(written[1:]))) if len(libraries) > 1 else (written,)
    )
    baseline: Model | None = None
    runs = ((texts, counts, order) for texts, counts in variants for order in orders)
    for run, (inputs, counts, order) in enumerate(runs):
        texts = _Texts(inputs, order, directory / str(run), counts)
        for route, result in _routes(texts):
            label = f"{run + 1}/{route}"
            if (
                isinstance(result, Refused)
                and isinstance(expected, dict)
                and route != "stored"
            ):
                try:
                    texts.check_refusals(
                        result, cast(list[dict[str, Any]], expected["refused"]), route
                    )
                except (AssertionError, KeyError) as mismatch:
                    failures.append(f"{label} refusals: {mismatch}")
                continue
            if isinstance(result, Exception):
                failures.append(f"{label} read: {type(result).__name__}: {result}")
                continue
            if isinstance(expected, dict):
                failures.append(f"{label} read succeeded; expected {expected}")
                continue
            if baseline is None:
                baseline = result
            elif result != baseline:
                failures.append(f"{label} model differs from the written order")
            for observation in case["expect"]:
                ((operation, spec),) = observation.items()
                if operation != "read":
                    try:
                        _observation(
                            result, operation, spec, texts, route, ordered=ordered
                        )
                    except (Exception, pytest.fail.Exception) as error:
                        failures.append(
                            f"{label} {operation}: {type(error).__name__}: {error}"
                        )
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize("case", case_parameters("fields"))
def test_field_case(case: dict[str, Any], tmp_path: Path) -> None:
    check_case(case, tmp_path)


@pytest.mark.parametrize("case", case_parameters("physical"))
def test_physical_case(case: dict[str, Any], tmp_path: Path) -> None:
    check_case(case, tmp_path)


@pytest.mark.parametrize("case", case_parameters("demands"))
def test_demand_case(case: dict[str, Any], tmp_path: Path) -> None:
    check_case(case, tmp_path, ordered=True)


@pytest.mark.parametrize("case", case_parameters("tables"))
def test_table_case(case: dict[str, Any], tmp_path: Path) -> None:
    check_case(case, tmp_path, ordered=True)
