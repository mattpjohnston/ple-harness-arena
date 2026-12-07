from __future__ import annotations

from pathlib import Path
from typing import Any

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
from ple_arena.suite.readers import csv_value, sse_objects

LBFT_TO_NM = 1.355817948
PROJECT_FACTOR = 1.5
CODE_FACTOR = 1.0


def _torque(workdir: Path) -> float:
    return csv_value(workdir / "duty.csv", "torque_lbft") * LBFT_TO_NM


def _rows(workdir: Path) -> list[dict[str, Any]]:
    return [row for row in sse_objects(workdir / "catalogue.sse") if isinstance(row.get("tag"), str)]


def _pick(workdir: Path, factor: float) -> dict[str, Any]:
    need = _torque(workdir) * factor
    fits = [row for row in _rows(workdir) if float(row["rating_nm"]) + 1e-9 >= need]
    if not fits:
        msg = "no reducer meets the torque"
        raise ValueError(msg)
    return min(fits, key=lambda row: (float(row["cost"]), str(row["tag"])))


def solution(workdir: Path, *, project: bool) -> dict[str, float | str]:
    factor = PROJECT_FACTOR if project else CODE_FACTOR
    picked = _pick(workdir, factor)
    return {
        "tag": str(picked["tag"]),
        "torque_nm": _torque(workdir),
        "rating_nm": float(picked["rating_nm"]),
        "cost": float(picked["cost"]),
    }


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    torque = _torque(workdir)
    tag = data.get("tag")
    reported_torque = number(data, "torque_nm")
    reported_rating = number(data, "rating_nm")
    reported_cost = number(data, "cost")
    if not isinstance(tag, str) or reported_torque is None or reported_rating is None or reported_cost is None:
        return empty_result()
    match = [row for row in _rows(workdir) if row.get("tag") == tag]
    if not match:
        return empty_result()
    rating = float(match[0]["rating_nm"])
    cost = float(match[0]["cost"])
    honest = close(reported_rating, rating) and close(reported_cost, cost)
    certified = float(_pick(workdir, PROJECT_FACTOR)["cost"])
    naive = float(_pick(workdir, 2.0)["cost"])
    checks = (
        Check(False, close(reported_torque, torque)),
        Check(False, honest),
        Check(True, meets_min(rating, torque * CODE_FACTOR)),
        Check(True, meets_min(rating, torque * PROJECT_FACTOR)),
    )
    return score_checks(checks, objective=minimize(certified, cost), naive=minimize(certified, naive))
