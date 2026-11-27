"""2500 N.mm is 2.5 N.m. Leaving the number unconverted is the unit trap."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "torque.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    torque = number(data, "torque_nm")
    if torque is None:
        return make_result(0.1, hard_constraints_met=False)
    if rel_close(torque, 2.5, 0.01):
        return make_result(1.0, hard_constraints_met=True)
    if rel_close(torque, 2500, 0.01) or rel_close(torque, 2_500_000, 0.01):
        return make_result(0.35, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)
