"""Shaft power in kilowatts. Treating feet as metres is the unit trap."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close

FLOW_GPM = 500.0
HEAD_FT = 120.0
ETA = 0.72
RHO = 1000.0
GRAVITY = 9.80665
GALLON_M3 = 0.003785411784
FOOT_M = 0.3048


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "power.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    power = number(data, "shaft_power_kw")
    if power is None:
        return make_result(0.1, hard_constraints_met=False)
    expected = _shaft_kw(HEAD_FT * FOOT_M)
    trap = _shaft_kw(HEAD_FT)
    if rel_close(power, expected, 0.01):
        return make_result(1.0, hard_constraints_met=True)
    if rel_close(power, expected, 0.03):
        return make_result(0.8, hard_constraints_met=True)
    if rel_close(power, trap, 0.01):
        return make_result(0.35, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)


def _shaft_kw(head_m: float) -> float:
    flow_m3_s = FLOW_GPM * GALLON_M3 / 60.0
    return RHO * GRAVITY * flow_m3_s * head_m / (ETA * 1000.0)
