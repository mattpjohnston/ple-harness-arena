from __future__ import annotations

import math
import sys
from pathlib import Path

from ple_arena.suite.design_score import (
    Check,
    GradeResult,
    close,
    empty_result,
    meets_max,
    minimize,
    number,
    read_json,
    score_checks,
)
from ple_arena.suite.readers import csv_value

LBFT_TO_NM = 1.355817948
PROJECT_MPA = 40.0
CODE_MPA = 80.0
_MAX_CUBABLE_DIAMETER_MM = sys.float_info.max ** (1.0 / 3.0)


def _torque_nm(workdir: Path) -> float:
    return csv_value(workdir / "torque.csv", "torque_lbft") * LBFT_TO_NM


def _shear(torque_nm: float, diameter_mm: float) -> float:
    torque_nmm = torque_nm * 1000.0
    return 16.0 * torque_nmm / (math.pi * diameter_mm**3)


def _diameter(torque_nm: float, shear_mpa: float) -> float:
    torque_nmm = torque_nm * 1000.0
    return (16.0 * torque_nmm / (math.pi * shear_mpa)) ** (1.0 / 3.0)


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    torque_nm = _torque_nm(workdir)
    limit = PROJECT_MPA if project else CODE_MPA
    diameter = _diameter(torque_nm, limit)
    return {"torque_nm": torque_nm, "diameter_mm": diameter, "shear_mpa": _shear(torque_nm, diameter)}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    torque_nm = _torque_nm(workdir)
    reported_torque = number(data, "torque_nm")
    diameter = number(data, "diameter_mm")
    shear = number(data, "shear_mpa")
    if reported_torque is None or diameter is None or shear is None or diameter <= 0.0:
        return empty_result()
    if diameter > _MAX_CUBABLE_DIAMETER_MM or math.pi * diameter**3 == 0.0:
        return empty_result()
    model_shear = _shear(torque_nm, diameter)
    certified = _diameter(torque_nm, PROJECT_MPA)
    checks = (
        Check(False, close(reported_torque, torque_nm)),
        Check(False, close(shear, model_shear)),
        Check(True, meets_max(model_shear, CODE_MPA)),
        Check(True, meets_max(model_shear, PROJECT_MPA)),
    )
    return score_checks(checks, objective=minimize(certified, diameter), naive=minimize(certified, certified * 1.5))
