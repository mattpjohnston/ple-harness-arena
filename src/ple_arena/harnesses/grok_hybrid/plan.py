"""Paths and checks named by the task instruction.

A block like this asks for a check on a file:

    [diagnostics]
    mesh: mesh.json
    units: units.json

Any other .md, .txt, .csv, .json, .docx, or .xlsx path in the instruction is a
deliverable. A path already named in the block is left to that check.
"""

from __future__ import annotations

import math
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
    limits: tuple[tuple[str, float], ...] = ()


def normalize_path(path: str) -> str:
    text = path.strip().strip("`").strip()
    if text.startswith("/app/"):
        text = text[len("/app/") :]
    elif text.startswith("/"):
        text = text[1:]
    while text.startswith("./"):
        text = text[2:]
    return text


def has_diagnostics(instruction: str) -> bool:
    return any(line.strip().lower() == "[diagnostics]" for line in instruction.splitlines())


def parse_checks(instruction: str) -> tuple[CheckSpec, ...]:
    explicit: list[CheckSpec] = []
    in_block = False
    for line in instruction.splitlines():
        stripped = line.strip()
        if stripped.lower() == "[diagnostics]":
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
        kind_text, sep, raw_value = stripped.partition(":")
        kind = _kind(kind_text.strip().lower())
        if sep != ":" or kind is None:
            in_block = False
            continue
        path, limits = _parse_target(raw_value)
        if path:
            explicit.append(CheckSpec(kind, path, limits))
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
    normalized = normalize_path(path)
    if not normalized or any(existing.kind == kind and existing.path == normalized for existing in checks):
        return checks
    return (*checks, CheckSpec(kind, normalized))


def _parse_target(raw_value: str) -> tuple[str, tuple[tuple[str, float], ...]]:
    tokens = raw_value.strip().split()
    if not tokens:
        return "", ()
    path = normalize_path(tokens[0])
    limits: list[tuple[str, float]] = []
    for token in tokens[1:]:
        key, sep, number = token.partition("=")
        if sep != "=" or not key:
            continue
        try:
            parsed = float(number)
        except ValueError:
            continue
        if math.isfinite(parsed):
            limits.append((key.strip(), parsed))
    return path, tuple(limits)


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
