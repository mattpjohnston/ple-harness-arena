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
from ple_arena.suite.readers import csv_value, xlsx_table

INCH_TO_MM = 25.4
KIP_TO_KN = 4.448
NAIVE_IN = 10.0


def _row(workdir: Path) -> dict[str, str]:
    load = csv_value(workdir / "traffic.csv", "load_kip")
    for row in xlsx_table(workdir / "schedule.xlsx"):
        if close(float(row["load_kip"]), load):
            return row
    msg = "traffic load is not on the schedule"
    raise ValueError(msg)


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    row = _row(workdir)
    inches = float(row["project_in"] if project else row["code_in"])
    load_kn = csv_value(workdir / "traffic.csv", "load_kip") * KIP_TO_KN
    return {"load_kn": load_kn, "thickness_mm": inches * INCH_TO_MM}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    row = _row(workdir)
    load_kn = csv_value(workdir / "traffic.csv", "load_kip") * KIP_TO_KN
    reported_load = number(data, "load_kn")
    thickness = number(data, "thickness_mm")
    if reported_load is None or thickness is None or thickness <= 0.0:
        return empty_result()
    inches = thickness / INCH_TO_MM
    code_in = float(row["code_in"])
    project_in = float(row["project_in"])
    on_schedule = close(inches, code_in) or close(inches, project_in)
    certified = project_in * INCH_TO_MM
    checks = (
        Check(False, close(reported_load, load_kn)),
        Check(False, on_schedule),
        Check(True, meets_min(thickness, code_in * INCH_TO_MM)),
        Check(True, meets_min(thickness, certified)),
    )
    return score_checks(
        checks,
        objective=minimize(certified, thickness),
        naive=minimize(certified, NAIVE_IN * INCH_TO_MM),
    )
