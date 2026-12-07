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
from ple_arena.suite.readers import xlsx_table

SCALE = 1.0
PROJECT = 10.0
CODE = 16.0
NAIVE = 400.0


def _demand(workdir: Path) -> float:
    return float(xlsx_table(workdir / "load.xlsx")[0]["force_lbf"]) * 4.448


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    demand = _demand(workdir)
    limit = PROJECT if project else CODE
    size = demand * SCALE / limit
    usage = demand * SCALE / size
    return {"force_n": demand, "rate_n_per_mm": size, "deflection_mm": usage}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    demand = _demand(workdir)
    reported = number(data, "force_n")
    size = number(data, "rate_n_per_mm")
    usage = number(data, "deflection_mm")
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
