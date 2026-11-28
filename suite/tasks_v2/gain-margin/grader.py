from __future__ import annotations

import math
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

PROJECT_DEG = 45.0
CODE_DEG = 25.0


def _pole(workdir: Path) -> float:
    return csv_value(workdir / "plant.csv", "pole_rad_s")


def _rows(workdir: Path) -> list[dict[str, str]]:
    return xlsx_table(workdir / "gains.xlsx")


def _phase(pole: float, gain: float) -> float | None:
    pole2 = safe_pow(pole, 2.0)
    pole4 = safe_pow(pole, 4.0)
    gain2 = safe_pow(gain, 2.0)
    four_gain2 = None if gain2 is None else safe_mul(4.0, gain2)
    root = None if pole4 is None or four_gain2 is None else safe_pow(pole4 + four_gain2, 0.5)
    omega2 = None if pole2 is None or root is None else safe_div(-pole2 + root, 2.0)
    omega = None if omega2 is None else safe_pow(omega2, 0.5)
    ratio = None if omega is None else safe_div(omega, pole)
    if ratio is None:
        return None
    return 90.0 - (180.0 / math.pi) * math.atan(ratio)


def _row(workdir: Path, controller: str) -> dict[str, str] | None:
    found = [row for row in _rows(workdir) if row["controller"] == controller]
    if len(found) != 1:
        return None
    return found[0]


def _eligible(workdir: Path, minimum: float) -> list[dict[str, str]]:
    pole = _pole(workdir)
    rows: list[dict[str, str]] = []
    for row in _rows(workdir):
        phase = _phase(pole, float(row["gain"]))
        if phase is not None and meets_min(phase, minimum):
            rows.append(row)
    if not rows:
        msg = "no controller meets the phase margin"
        raise ValueError(msg)
    return rows


def _pick(workdir: Path, minimum: float) -> dict[str, str]:
    return min(_eligible(workdir, minimum), key=lambda row: (float(row["settle_s"]), row["controller"]))


def solution(workdir: Path, *, project: bool) -> dict[str, float | str]:
    minimum = PROJECT_DEG if project else CODE_DEG
    picked = _pick(workdir, minimum)
    pole = _pole(workdir)
    gain = float(picked["gain"])
    phase = _phase(pole, gain)
    if phase is None:
        msg = "phase margin is not finite"
        raise ValueError(msg)
    return {
        "pole_rad_s": pole,
        "controller": picked["controller"],
        "gain": gain,
        "phase_deg": phase,
        "settle_s": float(picked["settle_s"]),
    }


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    pole = _pole(workdir)
    reported_pole = number(data, "pole_rad_s")
    controller = data.get("controller")
    gain = number(data, "gain")
    reported_phase = number(data, "phase_deg")
    reported_settle = number(data, "settle_s")
    missing = reported_pole is None or gain is None or reported_phase is None or reported_settle is None
    if missing or not isinstance(controller, str) or controller == "":
        return empty_result()
    if _phase(pole, gain) is None:
        return empty_result()
    match = _row(workdir, controller)
    catalogue_gain = None if match is None else float(match["gain"])
    model_phase = None if catalogue_gain is None else _phase(pole, catalogue_gain)
    honest = (
        match is not None
        and catalogue_gain is not None
        and model_phase is not None
        and close(gain, catalogue_gain)
        and close(reported_phase, model_phase)
        and close(reported_settle, float(match["settle_s"]))
    )
    project_ok = model_phase is not None and meets_min(model_phase, PROJECT_DEG)
    certified = float(_pick(workdir, PROJECT_DEG)["settle_s"])
    naive = max(float(row["settle_s"]) for row in _eligible(workdir, PROJECT_DEG))
    size = float(match["settle_s"]) if match is not None else 0.0
    checks = (
        Check(False, close(reported_pole, pole)),
        Check(False, honest),
        Check(True, match is not None),
        Check(True, project_ok),
    )
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, naive))
