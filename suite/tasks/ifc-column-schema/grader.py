"""IFC column schema. Right sizes with the wrong entity cap the score at 0.4."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "column.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    height = number(data, "height_mm")
    width = number(data, "width_mm")
    depth = number(data, "depth_mm")
    if height is None or width is None or depth is None:
        return make_result(0.0, hard_constraints_met=False)
    schema_ok = data.get("entity") == "IFCCOLUMN"
    size_ok = (
        width > 0
        and depth > 0
        and rel_close(height, 3600, 0.001)
        and rel_close(width, 300, 0.001)
        and rel_close(depth, 450, 0.001)
    )
    if schema_ok and size_ok:
        return make_result(1.0, hard_constraints_met=True)
    if size_ok:
        return make_result(0.4, hard_constraints_met=False)
    if schema_ok:
        return make_result(0.25, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)
