"""IFC-like column file. The length unit and the top elevation are hard checks.

A file that names the entities and still uses millimetres caps at 0.4.
"""

from __future__ import annotations

import re
from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result

_POINT = re.compile(r"IFCCARTESIANPOINT\(\(([^)]*)\)\)")
_UNIT = re.compile(r"IFCSIUNIT\(([^)]*)\)")
STOREY_M = 3.6


def grade(workdir: Path) -> GradeResult:
    path = workdir / "column.ifc"
    if not path.is_file():
        return make_result(0.0, hard_constraints_met=False)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return make_result(0.0, hard_constraints_met=False)
    if not text.strip():
        return make_result(0.0, hard_constraints_met=False)
    if "ISO-10303-21;" not in text or "END-ISO-10303-21;" not in text:
        return make_result(0.1, hard_constraints_met=False)
    unit_ok = _unit_metre(text)
    elevation_ok = _elevation_ok(text)
    flags = (
        "FILE_SCHEMA(('IFC4'))" in text,
        "IFCPROJECT(" in text,
        "IFCCOLUMN(" in text,
        "Pset_ColumnCommon" in text,
        "IFCBOOLEAN(.T.)" in text,
        unit_ok,
        elevation_ok,
    )
    fraction = sum(1 for flag in flags if flag) / len(flags)
    if unit_ok and elevation_ok:
        score = 1.0 if all(flags) else fraction
        return make_result(score, hard_constraints_met=True)
    return make_result(min(0.4, fraction), hard_constraints_met=False)


def _unit_metre(text: str) -> bool:
    for match in _UNIT.finditer(text):
        args = match.group(1)
        if "LENGTHUNIT" not in args:
            continue
        return "METRE" in args and "MILLI" not in args
    return False


def _elevation_ok(text: str) -> bool:
    points = _POINT.findall(text)
    if len(points) != 1:
        return False
    parts = [part.strip() for part in points[0].split(",")]
    if len(parts) != 3:
        return False
    try:
        elevation = float(parts[2])
    except ValueError:
        return False
    return abs(elevation - STOREY_M) <= 1e-6
