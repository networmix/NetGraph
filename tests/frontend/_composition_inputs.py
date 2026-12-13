"""Assemble the split test fixtures for the public records entry."""

from collections.abc import Iterable
from pathlib import Path

import yaml
from netlab_model import build_model


def compose_files(paths: Iterable[Path]):
    def merge(target, piece):
        for name, value in piece.items():
            if isinstance(value, dict):
                merge(target.setdefault(name, {}), value)
            else:
                assert name not in target or target[name] == value
                target[name] = value

    records = {}
    for path in paths:
        merge(records, yaml.safe_load(path.read_text()))
    return build_model(records)
