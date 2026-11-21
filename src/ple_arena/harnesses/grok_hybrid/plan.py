"""Paths and checks named by the task instruction.

A block like this asks for a check on a file:

    [diagnostics]
    mesh: mesh.json
    units: units.json

Any other .md, .txt, .csv, .json, .docx, or .xlsx path in the instruction is a
deliverable. A path already named in the block is left to that check.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

CheckKind = Literal["units", "mesh", "stability", "deliverable"]

_KINDS: frozenset[str] = frozenset({"units", "mesh", "stability", "deliverable"})
_SUFFIX = r"docx|xlsx|csv|json|md|txt"
_PATH = re.compile(
    rf"(?<![\w./-])(/(?:[\w.-]+/)*[\w.-]+\.(?:{_SUFFIX})|(?:[\w.-]+/)*[\w.-]+\.(?:{_SUFFIX}))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CheckSpec:
    kind: CheckKind
    path: str


def normalize_path(path: str) -> str:
    text = path.strip().strip("`").strip()
    if text.startswith("/app/"):
        text = text[len("/app/") :]
    elif text.startswith("/"):
        text = text[1:]
    while text.startswith("./"):
        text = text[2:]
    return text


def parse_checks(instruction: str) -> tuple[CheckSpec, ...]:
    explicit: list[CheckSpec] = []
    in_block = False
    for line in instruction.splitlines():
        stripped = line.strip()
        if stripped == "[diagnostics]":
            in_block = True
            continue
        if not in_block:
            continue
        if stripped == "":
            if explicit:
                in_block = False
            continue
        if stripped.startswith("#"):
            continue
        kind_text, sep, raw_path = stripped.partition(":")
        kind = _kind(kind_text.strip().lower())
        if sep != ":" or kind is None:
            in_block = False
            continue
        path = normalize_path(raw_path)
        if path:
            explicit.append(CheckSpec(kind, path))
    covered = {spec.path for spec in explicit}
    found = list(explicit)
    for match in _PATH.finditer(instruction):
        path = normalize_path(match.group(1))
        if not path or path in covered:
            continue
        covered.add(path)
        found.append(CheckSpec("deliverable", path))
    return tuple(found)


def with_check(checks: tuple[CheckSpec, ...], kind: CheckKind, path: str) -> tuple[CheckSpec, ...]:
    spec = CheckSpec(kind, normalize_path(path))
    if not spec.path or spec in checks:
        return checks
    return (*checks, spec)


def _kind(text: str) -> CheckKind | None:
    if text == "units":
        return "units"
    if text == "mesh":
        return "mesh"
    if text == "stability":
        return "stability"
    if text == "deliverable":
        return "deliverable"
    return None
