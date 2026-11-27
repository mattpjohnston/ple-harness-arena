"""Design score s = 0.4 p + 0.6 G O'.

O is t_min / t, clipped to 1. O_naive is t_min / 16 mm, the heavy baseline.
Breaking a hard constraint sets G to 0, so the score cannot exceed 0.4 p.
"""

from __future__ import annotations

import math
from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close

PRESSURE_MPA = 2.0
RADIUS_MM = 500.0
RADIUS_M = 0.5
LENGTH_M = 2.0
DENSITY = 7850.0
ALLOWABLE_MPA = 120.0
MAX_THICKNESS_MM = 30.0
NAIVE_THICKNESS_MM = 16.0


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "vessel.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    thickness_mm = number(data, "thickness_mm")
    mass_kg = number(data, "mass_kg")
    reported = number(data, "stress_mpa")
    if thickness_mm is None or thickness_mm <= 0:
        return make_result(0.05, hard_constraints_met=False)
    stress = PRESSURE_MPA * RADIUS_MM / thickness_mm
    stress_ok = stress <= ALLOWABLE_MPA * 1.001
    cap_ok = thickness_mm <= MAX_THICKNESS_MM
    mass_ok = mass_kg is not None and rel_close(mass_kg, _mass_kg(thickness_mm), 0.01)
    report_ok = reported is not None and rel_close(reported, stress, 0.01)
    met = (stress_ok, cap_ok, mass_ok, report_ok)
    fraction = sum(1 for flag in met if flag) / len(met)
    hard_ok = stress_ok and cap_ok
    t_min = PRESSURE_MPA * RADIUS_MM / ALLOWABLE_MPA
    objective = min(1.0, t_min / thickness_mm)
    naive = min(1.0, t_min / NAIVE_THICKNESS_MM)
    return make_result(_design_score(fraction, hard_ok, objective, naive), hard_constraints_met=hard_ok)


def _mass_kg(thickness_mm: float) -> float:
    thickness_m = thickness_mm / 1000.0
    return DENSITY * math.pi * ((RADIUS_M + thickness_m) ** 2 - RADIUS_M**2) * LENGTH_M


def _design_score(fraction: float, hard_ok: bool, objective: float, naive: float) -> float:
    gap = 1.0 - naive
    raw = (objective - naive) / gap if gap > 0.0 else (1.0 if objective >= 1.0 else 0.0)
    prime = min(1.0, max(0.0, raw))
    gate = 1.0 if hard_ok else 0.0
    return 0.4 * fraction + 0.6 * gate * prime
