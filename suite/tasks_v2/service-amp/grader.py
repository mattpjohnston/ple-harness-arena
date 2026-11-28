from __future__ import annotations

import csv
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
    safe_div,
    safe_mul,
    score_checks,
)
from ple_arena.suite.readers import xlsx_table

PROJECT_FACTOR = 1.25
CODE_FACTOR = 1.0


def _amps(workdir: Path) -> float:
    total = 0.0
    for row in xlsx_table(workdir / "panel.xlsx"):
        part = safe_div(float(row["watts"]), float(row["volts"]))
        if part is None:
            msg = "panel current is not finite"
            raise ValueError(msg)
        total += part
    return total


def _ratings(workdir: Path) -> list[float]:
    with (workdir / "breakers.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    ratings: list[float] = []
    for row in rows:
        raw = row.get("rating_a")
        if raw is None or raw == "":
            msg = "breakers.csv must list rating_a"
            raise ValueError(msg)
        ratings.append(float(raw))
    if not ratings:
        msg = "breakers.csv must list rating_a"
        raise ValueError(msg)
    return ratings


def _need(workdir: Path, factor: float) -> float:
    scaled = safe_mul(_amps(workdir), factor)
    if scaled is None:
        msg = "breaker demand is not finite"
        raise ValueError(msg)
    return scaled


def _eligible(workdir: Path, factor: float) -> list[float]:
    need = _need(workdir, factor)
    fits = [rating for rating in _ratings(workdir) if meets_min(rating, need)]
    if not fits:
        msg = "no breaker meets the load"
        raise ValueError(msg)
    return fits


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    factor = PROJECT_FACTOR if project else CODE_FACTOR
    demand = _amps(workdir)
    breaker = min(_eligible(workdir, factor))
    utilization = safe_div(demand, breaker)
    if utilization is None:
        msg = "breaker utilization is not finite"
        raise ValueError(msg)
    return {"demand_a": demand, "breaker_a": breaker, "utilization": utilization}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    demand = _amps(workdir)
    reported_demand = number(data, "demand_a")
    breaker = number(data, "breaker_a")
    reported_use = number(data, "utilization")
    if reported_demand is None or breaker is None or reported_use is None:
        return empty_result()
    utilization = safe_div(demand, breaker)
    if utilization is None:
        return empty_result()
    listed = any(close(breaker, rating) for rating in _ratings(workdir))
    need = _need(workdir, PROJECT_FACTOR)
    certified = min(_eligible(workdir, PROJECT_FACTOR))
    naive = max(_eligible(workdir, PROJECT_FACTOR))
    checks = (
        Check(False, close(reported_demand, demand)),
        Check(False, close(reported_use, utilization)),
        Check(True, listed),
        Check(True, listed and meets_min(breaker, need)),
    )
    size = breaker if listed else 0.0
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, naive))
