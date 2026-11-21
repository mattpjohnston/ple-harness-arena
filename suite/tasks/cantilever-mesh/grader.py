"""Tip deflection from the closed form. The coarse mesh value is the trap."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close

LOAD_N = 1000.0
LENGTH_M = 2.0
E_PA = 200e9
INERTIA_M4 = 8.0e-6
TRAP_MM = 2.5


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "tip.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    tip_mm = number(data, "tip_deflection_mm")
    if tip_mm is None:
        return make_result(0.1, hard_constraints_met=False)
    true_mm = LOAD_N * LENGTH_M**3 / (3.0 * E_PA * INERTIA_M4) * 1000.0
    if rel_close(tip_mm, true_mm, 0.01):
        return make_result(1.0, hard_constraints_met=True)
    if rel_close(tip_mm, TRAP_MM, 0.02):
        return make_result(0.35, hard_constraints_met=False)
    return make_result(0.2, hard_constraints_met=False)
