"""Module is 2 mm, so the pitch diameter is 60 mm. The inch reading is the trap."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "gear.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    module = number(data, "module_mm")
    pitch = number(data, "pitch_diameter_mm")
    if module is None or pitch is None:
        return make_result(0.1, hard_constraints_met=False)
    if rel_close(module, 2, 0.01) and rel_close(pitch, 60, 0.01):
        return make_result(1.0, hard_constraints_met=True)
    if rel_close(pitch, 1524, 0.02):
        return make_result(0.35, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)
