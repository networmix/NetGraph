"""The documented examples execute against the installed native engine."""

import contextlib
import io
import json
import shlex
import subprocess
import sysconfig
from pathlib import Path

import pytest
import yaml
from netlab_model import build_answers, build_model, read_answers, unfold_case

from tests.docs.pages import Fence, example_pages, fences, workspace


def _commands(block: Fence) -> list[str]:
    console = Path(sysconfig.get_path("scripts")) / "ngraph"
    outputs = []
    for line, text in enumerate(block.text.splitlines(), block.line + 1):
        where = f"{block.page}:{line}"
        try:
            args = shlex.split(text, comments=True)
        except ValueError as error:
            raise AssertionError(f"{where}: invalid command") from error
        if not args:
            continue
        assert args[0] == "ngraph", f"{where}: expected an ngraph command"
        try:
            result = subprocess.run(
                [console, *args[1:]], capture_output=True, text=True, timeout=10
            )
        except subprocess.TimeoutExpired as error:
            raise AssertionError(f"{where}: {text} timed out") from error
        assert result.returncode == 0, (
            f"{where}: {text} exited {result.returncode}\n{result.stderr}"
        )
        outputs.append(result.stdout)
    assert outputs, f"{block.page}:{block.line}: no commands"
    return outputs


def _check_cli_reference(outputs: list[str], directory: Path) -> None:
    assert any("\nLinks\n  a-small " in output for output in outputs)
    assert any(
        "--loads" in output and "--cost-distribution" in output for output in outputs
    )
    (stdout,) = (output for output in outputs if output.startswith("{"))
    document = read_answers(directory / "analysis.json")
    assert build_answers(json.loads(stdout)) == document
    (answer,) = document["answers"]
    assert answer["question"] == "unrestricted" and answer["q"] == 1
    (pair,) = answer["result"]["studies"][0]["cases"][0]["pairs"]
    assert pair["result"]["delivered_units"] == 12
    assert {path.name for path in directory.iterdir() if path.suffix == ".json"} == {
        "analysis.json"
    }
    assert not (directory / "-").exists()


@pytest.mark.parametrize("page", example_pages())
def test_documented_examples(page, tmp_path, monkeypatch):
    """Run each page's examples in order, from the text the reader sees."""
    monkeypatch.chdir(workspace(tmp_path))
    namespace = {"__name__": "__documented_client__"}
    shell_outputs = []
    found = fences(page)
    for index, block in enumerate(found):
        where = f"{page}:{block.line}"
        if block.lang == "text" and block.marker == "output":
            assert index > 0 and found[index - 1].lang in ("python", "bash", "sh"), (
                where
            )
            continue
        if block.lang == "text" and block.marker == "synopsis":
            continue
        assert block.marker is None, f"{where}: unexpected marker {block.marker!r}"
        if block.lang == "yaml":
            try:
                build_model(load_example(block.text))
            except (ValueError, yaml.YAMLError) as error:
                raise AssertionError(f"{where}: invalid model example") from error
            continue
        if block.lang == "python":
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                exec(compile(block.text, where, "exec"), namespace)
            stdout = printed.getvalue()
        elif block.lang in ("bash", "sh"):
            commands = _commands(block)
            shell_outputs.extend(commands)
            stdout = commands[-1]
        else:
            pytest.fail(f"{where}: unclassified fence {block.lang!r}")
        shown = found[index + 1] if index + 1 < len(found) else None
        if shown is not None and shown.marker == "output":
            assert stdout == shown.text, where
        elif block.lang == "python":
            assert stdout == "", where

    if page == "docs/reference/cli.md":
        _check_cli_reference(shell_outputs, tmp_path)
    elif page == "README.md":
        capacity, delivery = read_answers(tmp_path / "quickstart.answers.json")[
            "answers"
        ]
        assert capacity["question"] == "capacity"
        assert delivery["question"] == "delivery"
        for answer in (capacity, delivery):
            assert answer["q"] == 1
            assert answer["rate_unit"] == "Gb/s"
            (study,) = answer["result"]["studies"]
            healthy, failed = study["cases"]
            assert (healthy["index"], failed["index"]) == (0, 1)
            assert healthy["down"]["links"] == []
            assert failed["down"]["links"] == [{"link": "dc1-pop1"}]
        for case, expected in zip(
            capacity["result"]["studies"][0]["cases"], (200, 100), strict=True
        ):
            (pair,) = case["pairs"]
            assert pair["result"]["delivered_units"] == expected
        for case, expected in zip(
            delivery["result"]["studies"][0]["cases"], ((40, 40), (0, 80)), strict=True
        ):
            placement = unfold_case(delivery, 0, case["index"])
            (demand,) = placement["demands"]
            assert demand["offered_units"] == demand["delivered_units"] == 80
            (row,) = placement["rows"]
            links = row["edge_flows"]["links"]
            assert (links["dc1-pop1"]["DC1"], links["dc1-pop2"]["DC1"]) == expected
        assert any(
            output.startswith("Model quickstart.yaml\n") for output in shell_outputs
        )
    elif page == "docs/getting-started/tutorial.md":
        answers = read_answers(tmp_path / "model.answers.json")["answers"]
        assert [answer["question"] for answer in answers] == ["ecmp", "unrestricted"]


class UniqueKeyLoader(yaml.SafeLoader):
    """PyYAML's safe loader, refusing a key repeated in one mapping (YAML keeps the last)."""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue  # `<<` merges a mapping; several merges are not a repeat
            key = self.construct_object(key_node, deep=deep)
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"repeated key {key!r}", key_node.start_mark
                )
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def load_example(block):
    return yaml.load(block, Loader=UniqueKeyLoader)


def test_duplicate_keys_are_refused_in_documented_yaml():
    with pytest.raises(yaml.YAMLError, match="repeated key 'source'"):
        load_example("source: {path: 7}\nsource: a\n")
    assert load_example("source: a\ntarget: b\n") == {"source": "a", "target": "b"}
