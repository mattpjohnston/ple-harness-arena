"""Revised sheet. Sheet id, title, section and the span dimension are hard checks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ple_arena.suite.grading import GradeResult, make_result, number, read_json

SECTION = "UB 406x178x54"
CAMBER = "Camber 20 mm upwards"
STEEL = "All steel S275"


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "revised_sheet.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    flags = _flags(data)
    if flags is None:
        return make_result(0.1, hard_constraints_met=False)
    fraction = sum(1 for flag in flags.values() if flag) / len(flags)
    hard = flags["sheet"] and flags["title"] and flags["section"] and flags["dimension"]
    score = fraction if hard else min(0.4, fraction)
    return make_result(score, hard_constraints_met=hard)


def _flags(data: dict[str, Any]) -> dict[str, bool] | None:
    members = data.get("members")
    dimensions = data.get("dimensions")
    notes = data.get("notes")
    if not isinstance(members, list) or not isinstance(dimensions, list) or not isinstance(notes, list):
        return None
    member = next((item for item in members if isinstance(item, dict) and item.get("mark") == "B1"), None)
    dimension = next((item for item in dimensions if isinstance(item, dict) and item.get("id") == "D1"), None)
    if not isinstance(member, dict) or not isinstance(dimension, dict):
        return None
    span = number(member, "span_mm")
    drawn = number(dimension, "value_mm")
    return {
        "revision": data.get("revision") == "B",
        "sheet": data.get("sheet") == "S-201",
        "title": data.get("title") == "Roof beam B1",
        "section": member.get("section") == SECTION,
        "span": span is not None and span == 6000,
        "dimension": drawn is not None and drawn == 6000,
        "camber": CAMBER in notes,
        "steel": STEEL in notes,
    }
