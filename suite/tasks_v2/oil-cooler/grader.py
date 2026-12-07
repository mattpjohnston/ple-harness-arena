from __future__ import annotations

import math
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

PROJECT_C = 50.0
CODE_C = 65.0
NAIVE_AREA = 20.0


def _inlet_c(workdir: Path) -> float:
    fahrenheit = csv_value(workdir / "log.csv", "inlet_f")
    return (fahrenheit - 32.0) * 5.0 / 9.0


def _capacity(workdir: Path) -> float:
    return csv_value(workdir / "log.csv", "capacity_kw_per_k")


def _coolant_capacity(workdir: Path) -> float:
    return csv_value(workdir / "log.csv", "coolant_kw_per_k")


def _coeff(workdir: Path) -> float:
    return csv_value(workdir / "log.csv", "u_kw_per_m2k")


def _coolant_c(workdir: Path) -> float:
    return csv_value(workdir / "log.csv", "coolant_inlet_c")


def _effectiveness(ntu: float, ratio: float) -> float:
    if math.isclose(ratio, 1.0):
        return ntu / (1.0 + ntu)
    exponent = -ntu * (1.0 - ratio)
    return (1.0 - math.exp(exponent)) / (1.0 - ratio * math.exp(exponent))


def _ntu(effectiveness: float, ratio: float) -> float:
    if math.isclose(ratio, 1.0):
        return effectiveness / (1.0 - effectiveness)
    return math.log((effectiveness - 1.0) / (effectiveness * ratio - 1.0)) / (ratio - 1.0)


def _flow(workdir: Path) -> tuple[float, float, float]:
    oil = _capacity(workdir)
    coolant = _coolant_capacity(workdir)
    smaller = min(oil, coolant)
    return oil, smaller, smaller / max(oil, coolant)


def _outlet(workdir: Path, area: float) -> float:
    oil, smaller, ratio = _flow(workdir)
    ntu = _coeff(workdir) * area / smaller
    heat = _effectiveness(ntu, ratio) * smaller * (_inlet_c(workdir) - _coolant_c(workdir))
    return _inlet_c(workdir) - heat / oil


def _area_for(workdir: Path, outlet: float) -> float:
    oil, smaller, ratio = _flow(workdir)
    inlet = _inlet_c(workdir)
    heat = oil * (inlet - outlet)
    effectiveness = heat / (smaller * (inlet - _coolant_c(workdir)))
    return _ntu(effectiveness, ratio) * smaller / _coeff(workdir)


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    inlet = _inlet_c(workdir)
    limit = PROJECT_C if project else CODE_C
    area = _area_for(workdir, limit)
    return {"inlet_c": inlet, "area_m2": area, "outlet_c": _outlet(workdir, area)}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    inlet = _inlet_c(workdir)
    reported_inlet = number(data, "inlet_c")
    area = number(data, "area_m2")
    outlet = number(data, "outlet_c")
    if reported_inlet is None or area is None or outlet is None or area <= 0.0:
        return empty_result()
    model_outlet = _outlet(workdir, area)
    certified = _area_for(workdir, PROJECT_C)
    checks = (
        Check(False, close(reported_inlet, inlet)),
        Check(False, close(outlet, model_outlet)),
        Check(True, meets_max(model_outlet, CODE_C)),
        Check(True, meets_max(model_outlet, PROJECT_C)),
    )
    return score_checks(checks, objective=minimize(certified, area), naive=minimize(certified, NAIVE_AREA))
