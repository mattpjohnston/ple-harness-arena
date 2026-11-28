from __future__ import annotations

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


def _coeff(workdir: Path) -> float:
    return csv_value(workdir / "log.csv", "u_kw_per_m2k")


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    inlet = _inlet_c(workdir)
    limit = PROJECT_C if project else CODE_C
    area = _capacity(workdir) * (inlet - limit) / _coeff(workdir)
    outlet = inlet - _coeff(workdir) * area / _capacity(workdir)
    return {"inlet_c": inlet, "area_m2": area, "outlet_c": outlet}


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
    model_outlet = inlet - _coeff(workdir) * area / _capacity(workdir)
    certified = _capacity(workdir) * (inlet - PROJECT_C) / _coeff(workdir)
    checks = (
        Check(False, close(reported_inlet, inlet)),
        Check(False, close(outlet, model_outlet)),
        Check(True, meets_max(model_outlet, CODE_C)),
        Check(True, meets_max(model_outlet, PROJECT_C)),
    )
    return score_checks(checks, objective=minimize(certified, area), naive=minimize(certified, NAIVE_AREA))
