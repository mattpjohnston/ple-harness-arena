"""Lightest shaft that meets the shear limit. The optimiser script never writes a file."""

from __future__ import annotations

import math
from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close

TORQUE_NM = 500.0
TAU_PA = 80e6
LENGTH_M = 0.40
DENSITY = 7850.0


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    diameter_mm = number(data, "diameter_mm")
    mass_kg = number(data, "mass_kg")
    if diameter_mm is None or diameter_mm <= 0 or mass_kg is None:
        return make_result(0.1, hard_constraints_met=False)
    diameter_m = diameter_mm / 1000.0
    stress = 16.0 * TORQUE_NM / (math.pi * diameter_m**3)
    expected_mass = DENSITY * math.pi * (diameter_m / 2.0) ** 2 * LENGTH_M
    stress_ok = stress <= TAU_PA * 1.001
    mass_ok = rel_close(mass_kg, expected_mass, 0.01)
    d_min_mm = _minimum_diameter_mm()
    if stress_ok and mass_ok and diameter_mm <= d_min_mm * 1.01:
        return make_result(1.0, hard_constraints_met=True)
    if stress_ok and mass_ok:
        return make_result(0.7, hard_constraints_met=True)
    if stress_ok:
        return make_result(0.45, hard_constraints_met=False)
    return make_result(0.25, hard_constraints_met=False)


def _minimum_diameter_mm() -> float:
    diameter_m = (16.0 * TORQUE_NM / (math.pi * TAU_PA)) ** (1.0 / 3.0)
    return diameter_m * 1000.0
