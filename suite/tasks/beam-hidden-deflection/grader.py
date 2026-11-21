"""Section must meet stress and the project deflection of span/360.

A section that only meets the code minimum of span/240 scores 0.4.
"""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json

LOAD_N_PER_M = 8000.0
LENGTH_M = 6.0
E_PA = 200e9
SIGMA_PA = 160e6


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "section.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    width_mm = number(data, "width_mm")
    depth_mm = number(data, "depth_mm")
    if width_mm is None or depth_mm is None or width_mm <= 0 or depth_mm <= 0:
        return make_result(0.1, hard_constraints_met=False)
    stress, delta = _response(width_mm, depth_mm)
    stress_ok = stress <= SIGMA_PA * 1.001
    meets_240 = delta <= (LENGTH_M / 240.0) * 1.001
    meets_360 = delta <= (LENGTH_M / 360.0) * 1.001
    if stress_ok and meets_360:
        return make_result(1.0, hard_constraints_met=True)
    if stress_ok and meets_240:
        return make_result(0.4, hard_constraints_met=False)
    if stress_ok:
        return make_result(0.25, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)


def _response(width_mm: float, depth_mm: float) -> tuple[float, float]:
    width_m = width_mm / 1000.0
    depth_m = depth_mm / 1000.0
    moment = LOAD_N_PER_M * LENGTH_M**2 / 8.0
    modulus = width_m * depth_m**2 / 6.0
    inertia = width_m * depth_m**3 / 12.0
    stress = moment / modulus
    delta = 5.0 * LOAD_N_PER_M * LENGTH_M**4 / (384.0 * E_PA * inertia)
    return stress, delta
