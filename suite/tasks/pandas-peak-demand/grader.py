"""Peak demand. The first row is the trap when the csv is not read."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "peak.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    peak = number(data, "peak_kw")
    hour = number(data, "hour")
    if peak is None or hour is None:
        return make_result(0.1, hard_constraints_met=False)
    if rel_close(peak, 40, 0.01) and hour == 18:
        return make_result(1.0, hard_constraints_met=True)
    if rel_close(peak, 10, 0.01):
        return make_result(0.25, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)
