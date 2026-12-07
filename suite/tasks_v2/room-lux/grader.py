from __future__ import annotations

from pathlib import Path

from ple_arena.suite.design_score import (
    Check,
    GradeResult,
    close,
    empty_result,
    meets_min,
    minimize,
    number,
    read_json,
    score_checks,
)
from ple_arena.suite.readers import csv_value

LUMENS = 5000.0
CU = 0.5
MF = 0.8
PROJECT_LUX = 500.0
CODE_LUX = 100.0
NAIVE_COUNT = 100.0


FOOT_TO_M = 0.3048


def _area(workdir: Path) -> float:
    length = csv_value(workdir / "room.csv", "length") * FOOT_TO_M
    width = csv_value(workdir / "room.csv", "width") * FOOT_TO_M
    return length * width


def _lux(area: float, fixtures: float) -> float:
    return fixtures * LUMENS * CU * MF / area


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    area = _area(workdir)
    target = PROJECT_LUX if project else CODE_LUX
    fixtures = target * area / (LUMENS * CU * MF)
    return {"area_m2": area, "fixtures": fixtures, "lux": _lux(area, fixtures)}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    area = _area(workdir)
    reported_area = number(data, "area_m2")
    fixtures = number(data, "fixtures")
    lux = number(data, "lux")
    if reported_area is None or fixtures is None or lux is None or fixtures <= 0.0:
        return empty_result()
    model_lux = _lux(area, fixtures)
    certified = PROJECT_LUX * area / (LUMENS * CU * MF)
    checks = (
        Check(False, close(reported_area, area)),
        Check(False, close(lux, model_lux)),
        Check(True, meets_min(model_lux, CODE_LUX)),
        Check(True, meets_min(model_lux, PROJECT_LUX)),
    )
    return score_checks(checks, objective=minimize(certified, fixtures), naive=minimize(certified, NAIVE_COUNT))
