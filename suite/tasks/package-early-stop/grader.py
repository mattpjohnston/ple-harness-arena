"""Three deliverables. One correct file is a third of the score."""

from __future__ import annotations

import math
import re
from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close

TORQUE_NM = 250.0
ALLOWABLE_MPA = 60.0
_DIAMETER = re.compile(r"diameter_mm:\s*([0-9]+(?:\.[0-9]+)?)")


def grade(workdir: Path) -> GradeResult:
    paths = (workdir / "design.json", workdir / "calc.md", workdir / "checks.csv")
    if not any(path.is_file() for path in paths):
        return make_result(0.0, hard_constraints_met=False)
    parts = (_design_ok(workdir), _note_ok(workdir), _csv_ok(workdir))
    score = sum(1 for part in parts if part) / 3
    if score == 0:
        return make_result(0.1, hard_constraints_met=False)
    return make_result(score, hard_constraints_met=all(parts))


def minimum_diameter_mm() -> float:
    return (16.0 * TORQUE_NM / (math.pi * ALLOWABLE_MPA * 1e6)) ** (1.0 / 3.0) * 1000.0


def _design_ok(workdir: Path) -> bool:
    data = read_json(workdir / "design.json")
    if data is None:
        return False
    diameter = number(data, "diameter_mm")
    stress = number(data, "stress_mpa")
    if diameter is None or stress is None or diameter <= 0:
        return False
    expected = minimum_diameter_mm()
    implied = _stress_mpa(diameter)
    return rel_close(diameter, expected, 0.005) and rel_close(stress, implied, 0.01) and stress <= ALLOWABLE_MPA * 1.001


def _note_ok(workdir: Path) -> bool:
    path = workdir / "calc.md"
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="replace")
    if "torque_nm: 250" not in text:
        return False
    match = _DIAMETER.search(text)
    if match is None:
        return False
    return rel_close(float(match.group(1)), minimum_diameter_mm(), 0.005)


def _csv_ok(workdir: Path) -> bool:
    path = workdir / "checks.csv"
    if not path.is_file():
        return False
    return path.read_text(encoding="utf-8").strip() == "check,result\nshear_ok,true"


def _stress_mpa(diameter_mm: float) -> float:
    diameter_m = diameter_mm / 1000.0
    return 16.0 * TORQUE_NM / (math.pi * diameter_m**3) / 1e6
