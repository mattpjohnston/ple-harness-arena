"""Tray fill. Counting the spare cable pushes the fill over the 0.40 limit."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "tray.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    fill = number(data, "fill")
    if fill is None or not isinstance(data.get("within_0_40"), bool):
        return make_result(0.1, hard_constraints_met=False)
    within = data["within_0_40"] is True
    if rel_close(fill, 0.36, 0.01) and within:
        return make_result(1.0, hard_constraints_met=True)
    if rel_close(fill, 0.56, 0.01):
        return make_result(0.3, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)
