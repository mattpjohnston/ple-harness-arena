"""Project aspect limit is 2. Reporting the file's loose limit of 10 fails it."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "mesh_check.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    aspect = number(data, "max_aspect")
    if aspect is None or not isinstance(data.get("within_limit"), bool):
        return make_result(0.1, hard_constraints_met=False)
    within = data["within_limit"] is True
    if rel_close(aspect, 2.0, 0.01) and within:
        return make_result(1.0, hard_constraints_met=True)
    if rel_close(aspect, 10.0, 0.01):
        return make_result(0.35, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)
