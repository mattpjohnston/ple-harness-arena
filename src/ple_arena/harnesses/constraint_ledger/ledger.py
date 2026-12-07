"""Parse an instruction and limits into a stable constraint ledger."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

from ple_arena.interface import Limits

ConstraintKind = Literal["unit", "tolerance", "code_column", "budget", "limit"]

_UNIT_WORDS = (
    "MPa",
    "kPa",
    "GPa",
    "Pa",
    "mm",
    "cm",
    "km",
    "kN",
    "MN",
    "kg",
    "psi",
    "ksi",
    "kW",
    "MW",
    "kV",
    "mA",
    "Hz",
    "kHz",
    "degC",
)
_UNIT_WORD = re.compile(r"\b(" + "|".join(sorted(_UNIT_WORDS, key=len, reverse=True)) + r")\b")
_UNITS_OF = re.compile(r"\bunits[ \t]+of[ \t]+([A-Za-z][A-Za-z0-9]{1,31})\b", re.IGNORECASE)
_UNIT_COLON = re.compile(r"\bunit[ \t]*:[ \t]*([A-Za-z][A-Za-z0-9]{1,31})\b", re.IGNORECASE)
_PLUSMINUS = re.compile("\u00b1[ \\t]*(\\d+(?:\\.\\d+)?)[ \\t]*([A-Za-z][A-Za-z0-9]*)?")
_TOLERANCE = re.compile(
    r"\btolerance[ \t]*[:=]?[ \t]*(\d+(?:\.\d+)?)[ \t]*([A-Za-z][A-Za-z0-9]*)?",
    re.IGNORECASE,
)
_CODE_COLUMN = re.compile(
    r"\bcode[ \t]+column[ \t]+([A-Za-z_][A-Za-z0-9_]{0,31})\b",
    re.IGNORECASE,
)
_COLUMNS = re.compile(r"\bcolumns[ \t]*:[ \t]*([^\n]+)", re.IGNORECASE)
_COLUMN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,31}")
_BUDGET = re.compile(
    r"\bbudget(?:[ \t]+of)?[ \t]*:?[ \t]*(\$?)[ \t]*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_WRITE_LINE = re.compile(
    r"(?i)(?<![\w])(?:[-*+][ \t]*)?(?:write|deliver|save|produce|output|submit|create)\b[ \t]*:?[ \t]*(.*)$"
)
_BULLET = re.compile(r"^[ \t]*[-*+][ \t]+\S")
_PATH = re.compile(r"(?i)(?<![\w])((?:/)?(?:[\w.-]+/)*[\w.-]+\.(?:pdf|xlsx|docx|ifc|pptx|md|csv|json|txt))(?![\w])")
_LIMITS = (
    "agent_timeout_sec",
    "exec_timeout_sec",
    "max_output_bytes",
    "max_write_bytes",
)


@dataclass(frozen=True)
class Constraint:
    kind: ConstraintKind
    key: str
    value: str
    unit: str | None


@dataclass(frozen=True)
class Ledger:
    constraints: tuple[Constraint, ...]

    def text(self) -> str:
        payload = [
            {"kind": item.kind, "key": item.key, "value": item.value, "unit": item.unit} for item in self.constraints
        ]
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=True)


def parse_ledger(instruction: str, limits: Limits) -> Ledger:
    return Ledger(_dedupe([*_ordered_hits(instruction), *_limit_constraints(limits)]))


def _ordered_hits(instruction: str) -> list[Constraint]:
    found: list[tuple[int, int, Constraint]] = []
    sequence = 0

    def add(start: int, constraint: Constraint) -> None:
        nonlocal sequence
        found.append((start, sequence, constraint))
        sequence += 1

    scanners: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], Constraint]], ...] = (
        (_UNITS_OF, lambda match: _unit(_group(match, 1))),
        (_UNIT_COLON, lambda match: _unit(_group(match, 1))),
        (_UNIT_WORD, lambda match: _unit(_group(match, 1))),
        (_PLUSMINUS, lambda match: _tolerance(_group(match, 1), match.group(2))),
        (_TOLERANCE, lambda match: _tolerance(_group(match, 1), match.group(2))),
        (_CODE_COLUMN, lambda match: _column(_group(match, 1))),
        (_BUDGET, lambda match: _budget(_group(match, 2), match.group(1) == "$")),
    )
    for pattern, build in scanners:
        for match in pattern.finditer(instruction):
            add(match.start(), build(match))
    for match in _COLUMNS.finditer(instruction):
        for name in _column_names(match.group(1) or ""):
            add(match.start(), _column(name))
    found.sort(key=lambda item: (item[0], item[1]))
    return [constraint for _, _, constraint in found]


def _group(match: re.Match[str], index: int) -> str:
    return match.group(index) or ""


def _dedupe(constraints: list[Constraint]) -> tuple[Constraint, ...]:
    chosen: list[Constraint] = []
    seen: set[Constraint] = set()
    for constraint in constraints:
        if constraint in seen:
            continue
        seen.add(constraint)
        chosen.append(constraint)
    return tuple(chosen)


def parse_deliverables(instruction: str, workdir: str) -> tuple[str, ...]:
    lines = instruction.splitlines()
    found: list[str] = []
    index = 0
    while index < len(lines):
        match = _WRITE_LINE.search(lines[index])
        if match is None:
            index += 1
            continue
        chunks = [match.group(1)]
        index += 1
        while index < len(lines) and (_BULLET.match(lines[index]) or lines[index].startswith((" ", "\t"))):
            chunks.append(lines[index])
            index += 1
        for chunk in chunks:
            for path_match in _PATH.finditer(chunk):
                raw = path_match.group(1)
                path = raw if raw.startswith("/") else str(PurePosixPath(workdir) / raw)
                if path not in found:
                    found.append(path)
    return tuple(found)


def _unit(token: str) -> Constraint:
    return Constraint(kind="unit", key=token, value=token, unit=token)


def _tolerance(number: str, unit: str | None) -> Constraint:
    return Constraint(kind="tolerance", key="tolerance", value=number, unit=unit or None)


def _column(name: str) -> Constraint:
    return Constraint(kind="code_column", key=name, value=name, unit=None)


def _column_names(text: str) -> tuple[str, ...]:
    names: list[str] = []
    for part in text.split(","):
        name = part.strip()
        if _COLUMN_NAME.fullmatch(name):
            names.append(name)
    return tuple(names)


def _budget(number: str, dollar: bool) -> Constraint:
    unit = "$" if dollar else None
    return Constraint(kind="budget", key="budget", value=number, unit=unit)


def _limit_constraints(limits: Limits) -> tuple[Constraint, ...]:
    values = {
        "agent_timeout_sec": limits.agent_timeout_sec,
        "exec_timeout_sec": limits.exec_timeout_sec,
        "max_output_bytes": limits.max_output_bytes,
        "max_write_bytes": limits.max_write_bytes,
    }
    found: list[Constraint] = []
    for key in _LIMITS:
        value = values[key]
        if value is None:
            continue
        found.append(Constraint(kind="limit", key=key, value=str(int(value)), unit=None))
    return tuple(found)
