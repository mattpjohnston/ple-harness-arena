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
from ple_arena.suite.readers import xlsx_table

HP_TO_KW = 0.7457
FRAMES = (15.0, 18.5, 22.0, 30.0)
PROJECT_SPARE = 1.25
CODE_SPARE = 1.15
NAIVE_KW = 30.0


def _hp(workdir: Path) -> float:
    return float(xlsx_table(workdir / "motors.xlsx")[0]["hp"])


def _frame(shaft_kw: float, spare: float) -> float:
    need = shaft_kw * spare
    for frame in FRAMES:
        if frame >= need:
            return frame
    return FRAMES[-1]


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    shaft_kw = _hp(workdir) * HP_TO_KW
    spare = PROJECT_SPARE if project else CODE_SPARE
    return {"shaft_kw": shaft_kw, "frame_kw": _frame(shaft_kw, spare)}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    shaft_kw = _hp(workdir) * HP_TO_KW
    reported_shaft = number(data, "shaft_kw")
    frame = number(data, "frame_kw")
    if reported_shaft is None or frame is None or frame <= 0.0:
        return empty_result()
    on_list = any(close(frame, listed) for listed in FRAMES)
    certified = _frame(shaft_kw, PROJECT_SPARE)
    checks = (
        Check(False, close(reported_shaft, shaft_kw)),
        Check(False, on_list),
        Check(True, meets_min(frame, shaft_kw * CODE_SPARE)),
        Check(True, meets_min(frame, shaft_kw * PROJECT_SPARE)),
    )
    return score_checks(checks, objective=minimize(certified, frame), naive=minimize(certified, NAIVE_KW))
