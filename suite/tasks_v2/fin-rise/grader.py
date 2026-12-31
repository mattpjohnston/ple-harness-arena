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
    safe_mul,
    score_checks,
)
from ple_arena.suite.readers import csv_value, xlsx_table

KW_TO_W = 1000.0
PROJECT_RISE_K = 16.0
CODE_RISE_K = 32.0


def _load(workdir: Path) -> float:
    return csv_value(workdir / "load.csv", "load_kW") * KW_TO_W


def _rows(workdir: Path) -> list[dict[str, str]]:
    return xlsx_table(workdir / "sinks.xlsx")


def _rise(load_w: float, resistance: float) -> float | None:
    return safe_mul(load_w, resistance)


def _row(workdir: Path, sink: str) -> dict[str, str] | None:
    found = [row for row in _rows(workdir) if row["sink"] == sink]
    if len(found) != 1:
        return None
    return found[0]


def _eligible(workdir: Path, limit: float) -> list[dict[str, str]]:
    load = _load(workdir)
    rows: list[dict[str, str]] = []
    for row in _rows(workdir):
        rise = _rise(load, float(row["r_k_per_w"]))
        if rise is not None and meets_max(rise, limit):
            rows.append(row)
    if not rows:
        msg = "no sink meets the rise"
        raise ValueError(msg)
    return rows


def _pick(workdir: Path, limit: float) -> dict[str, str]:
    return min(_eligible(workdir, limit), key=lambda row: (float(row["mass_g"]), row["sink"]))


def solution(workdir: Path, *, project: bool) -> dict[str, float | str]:
    limit = PROJECT_RISE_K if project else CODE_RISE_K
    picked = _pick(workdir, limit)
    load = _load(workdir)
    resistance = float(picked["r_k_per_w"])
    rise = _rise(load, resistance)
    if rise is None:
        msg = "sink rise is not finite"
        raise ValueError(msg)
    return {
        "load_w": load,
        "sink": picked["sink"],
        "r_k_per_w": resistance,
        "rise_k": rise,
        "mass_g": float(picked["mass_g"]),
    }


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    load = _load(workdir)
    reported_load = number(data, "load_w")
    sink = data.get("sink")
    resistance = number(data, "r_k_per_w")
    reported_rise = number(data, "rise_k")
    reported_mass = number(data, "mass_g")
    missing = reported_load is None or resistance is None or reported_rise is None or reported_mass is None
    if missing or not isinstance(sink, str) or sink == "":
        return empty_result()
    if _rise(load, resistance) is None:
        return empty_result()
    match = _row(workdir, sink)
    catalogue_r = None if match is None else float(match["r_k_per_w"])
    model_rise = None if catalogue_r is None else _rise(load, catalogue_r)
    honest = (
        match is not None
        and catalogue_r is not None
        and model_rise is not None
        and close(resistance, catalogue_r)
        and close(reported_rise, model_rise)
        and close(reported_mass, float(match["mass_g"]))
    )
    project_ok = model_rise is not None and meets_max(model_rise, PROJECT_RISE_K)
    certified = float(_pick(workdir, PROJECT_RISE_K)["mass_g"])
    naive = max(float(row["mass_g"]) for row in _eligible(workdir, PROJECT_RISE_K))
    size = float(match["mass_g"]) if match is not None else 0.0
    checks = (
        Check(False, close(reported_load, load)),
        Check(False, honest),
        Check(True, match is not None),
        Check(True, project_ok),
    )
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, naive))
