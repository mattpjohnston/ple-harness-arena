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

SCALE = 1.0
PROJECT = 1.25
CODE = 2.0
NAIVE = 5.0


def _demand(workdir: Path) -> float:
    return csv_value(workdir / "runoff.csv", "Q_cfs") * 0.028316846592


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    demand = _demand(workdir)
    limit = PROJECT if project else CODE
    size = demand * SCALE / limit
    usage = demand * SCALE / size
    return {"demand_m3_s": demand, "area_m2": size, "velocity_m_s": usage}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    demand = _demand(workdir)
    reported = number(data, "demand_m3_s")
    size = number(data, "area_m2")
    usage = number(data, "velocity_m_s")
    if reported is None or size is None or usage is None or size <= 0.0:
        return empty_result()
    model_usage = demand * SCALE / size
    certified = demand * SCALE / PROJECT
    checks = (
        Check(False, close(reported, demand)),
        Check(False, close(usage, model_usage)),
        Check(True, meets_max(model_usage, CODE)),
        Check(True, meets_max(model_usage, PROJECT)),
    )
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, NAIVE))
