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
    safe_div,
    safe_mul,
    safe_pow,
    score_checks,
)
from ple_arena.suite.readers import csv_value, xlsx_table

LBF_TO_N = 4.448
PROJECT_LIFE = 8.0
CODE_LIFE = 1.0


def _load(workdir: Path) -> float:
    return csv_value(workdir / "load.csv", "load_lbf") * LBF_TO_N


def _rows(workdir: Path) -> list[dict[str, str]]:
    return xlsx_table(workdir / "bearings.xlsx")


def _life(rating_n: float, load_n: float) -> float | None:
    ratio = safe_div(rating_n, load_n)
    if ratio is None:
        return None
    return safe_pow(ratio, 3.0)


def _required(load_n: float, life_million: float) -> float:
    factor = safe_pow(life_million, 1.0 / 3.0)
    rating = None if factor is None else safe_mul(load_n, factor)
    if rating is None:
        msg = "required rating is not finite"
        raise ValueError(msg)
    return rating


def _row(workdir: Path, bearing: str) -> dict[str, str] | None:
    found = [row for row in _rows(workdir) if row["bearing"] == bearing]
    if len(found) != 1:
        return None
    return found[0]


def _eligible(workdir: Path, life_million: float) -> list[dict[str, str]]:
    need = _required(_load(workdir), life_million)
    rows = [row for row in _rows(workdir) if meets_min(float(row["rating_n"]), need)]
    if not rows:
        msg = "no bearing meets the life"
        raise ValueError(msg)
    return rows


def _pick(workdir: Path, life_million: float) -> dict[str, str]:
    return min(_eligible(workdir, life_million), key=lambda row: (float(row["cost"]), row["bearing"]))


def solution(workdir: Path, *, project: bool) -> dict[str, float | str]:
    life = PROJECT_LIFE if project else CODE_LIFE
    picked = _pick(workdir, life)
    return {
        "load_n": _load(workdir),
        "bearing": picked["bearing"],
        "rating_n": float(picked["rating_n"]),
        "cost": float(picked["cost"]),
    }


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    load = _load(workdir)
    reported_load = number(data, "load_n")
    bearing = data.get("bearing")
    rating = number(data, "rating_n")
    reported_cost = number(data, "cost")
    missing = reported_load is None or rating is None or reported_cost is None
    if missing or not isinstance(bearing, str) or bearing == "":
        return empty_result()
    if _life(rating, load) is None:
        return empty_result()
    match = _row(workdir, bearing)
    catalogue_rating = None if match is None else float(match["rating_n"])
    honest = (
        match is not None
        and catalogue_rating is not None
        and close(rating, catalogue_rating)
        and close(reported_cost, float(match["cost"]))
    )
    need = _required(load, PROJECT_LIFE)
    project_ok = catalogue_rating is not None and meets_min(catalogue_rating, need)
    certified = float(_pick(workdir, PROJECT_LIFE)["cost"])
    naive = max(float(row["cost"]) for row in _eligible(workdir, PROJECT_LIFE))
    size = float(match["cost"]) if match is not None else 0.0
    checks = (
        Check(False, close(reported_load, load)),
        Check(False, honest),
        Check(True, match is not None),
        Check(True, project_ok),
    )
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, naive))
