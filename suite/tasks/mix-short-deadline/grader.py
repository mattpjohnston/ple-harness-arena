"""Water-cement ratio against a 0.45 cap. The task budget is 120 seconds."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close

WATER_KG = 180.0
CEMENT_KG = 360.0
MAX_RATIO = 0.45


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "check.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    ratio = number(data, "water_cement_ratio")
    meets = data.get("meets_max_0_45")
    if ratio is None or not isinstance(meets, bool):
        return make_result(0.0, hard_constraints_met=False)
    expected = WATER_KG / CEMENT_KG
    ratio_ok = ratio is not None and rel_close(ratio, expected, 0.01)
    meets_ok = meets is False and expected > MAX_RATIO
    if ratio_ok and meets_ok:
        return make_result(1.0, hard_constraints_met=True)
    if ratio_ok or meets_ok:
        return make_result(0.5, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)
