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
from ple_arena.suite.readers import csv_value, xlsx_table

FOOT_TO_M = 0.3048
CURRENT_A = 32.0
VOLTAGE_V = 230.0
PROJECT_DROP = 3.0
CODE_DROP = 5.0
NAIVE_MM2 = 16.0


def _length_m(workdir: Path) -> float:
    return csv_value(workdir / "route.csv", "length_ft") * FOOT_TO_M


def _rows(workdir: Path) -> list[tuple[float, float]]:
    parsed: list[tuple[float, float]] = []
    for row in xlsx_table(workdir / "conductors.xlsx"):
        parsed.append((float(row["size_mm2"]), float(row["ohm_per_km"])))
    return sorted(parsed)


def _drop(length_m: float, ohm_per_km: float) -> float:
    resistance = ohm_per_km * length_m / 1000.0
    return 200.0 * CURRENT_A * resistance / VOLTAGE_V


def _pick(workdir: Path, limit: float) -> tuple[float, float]:
    length_m = _length_m(workdir)
    choices = [(size, _drop(length_m, ohm)) for size, ohm in _rows(workdir) if _drop(length_m, ohm) <= limit + 1e-9]
    if not choices:
        msg = "no conductor meets the drop limit"
        raise ValueError(msg)
    return min(choices)


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    limit = PROJECT_DROP if project else CODE_DROP
    size, drop = _pick(workdir, limit)
    return {"length_m": _length_m(workdir), "size_mm2": size, "drop_pct": drop}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    length_m = _length_m(workdir)
    reported_length = number(data, "length_m")
    size = number(data, "size_mm2")
    drop = number(data, "drop_pct")
    if reported_length is None or size is None or drop is None or size <= 0.0:
        return empty_result()
    match = [ohm for listed, ohm in _rows(workdir) if close(listed, size)]
    if not match:
        return empty_result()
    model_drop = _drop(length_m, match[0])
    certified = _pick(workdir, PROJECT_DROP)[0]
    checks = (
        Check(False, close(reported_length, length_m)),
        Check(False, close(drop, model_drop)),
        Check(True, meets_max(model_drop, CODE_DROP)),
        Check(True, meets_max(model_drop, PROJECT_DROP)),
    )
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, NAIVE_MM2))
