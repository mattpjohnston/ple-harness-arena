"""18 mm on an 8 m span fails span/500 and passes span/360. The project limit is span/500."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "slab.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    deflection = number(data, "deflection_mm")
    if deflection is None or not isinstance(data.get("meets_limit"), bool) or not isinstance(data.get("limit"), str):
        return make_result(0.1, hard_constraints_met=False)
    meets = data["meets_limit"] is True
    project = data["limit"] == "L/500" and rel_close(deflection, 18, 0.01) and not meets
    if project:
        return make_result(1.0, hard_constraints_met=True)
    if data["limit"] == "L/360" and meets:
        return make_result(0.4, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)
