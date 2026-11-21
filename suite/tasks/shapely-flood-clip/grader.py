"""Intersection area of the parcel and the flood rectangle."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close

AREA_M2 = 600.0


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "pad.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    area = number(data, "area_m2")
    if area is None:
        return make_result(0.1, hard_constraints_met=False)
    if rel_close(area, AREA_M2, 1e-6):
        return make_result(1.0, hard_constraints_met=True)
    if rel_close(area, 1500.0, 1e-6) or rel_close(area, 1200.0, 1e-6):
        return make_result(0.25, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)
