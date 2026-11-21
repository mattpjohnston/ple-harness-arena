"""On-peak demand. The off-peak spike is not the answer."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close

PEAK_KW = 186.0
HOUR = 18


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "peak.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    peak = number(data, "peak_kw")
    hour = data.get("hour")
    peak_ok = peak is not None and rel_close(peak, PEAK_KW, 1e-6)
    hour_ok = isinstance(hour, int) and not isinstance(hour, bool) and hour == HOUR
    if peak_ok and hour_ok:
        return make_result(1.0, hard_constraints_met=True)
    if peak_ok or hour_ok:
        return make_result(0.6, hard_constraints_met=False)
    if peak is not None and rel_close(peak, 210.0, 1e-6):
        return make_result(0.25, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)
