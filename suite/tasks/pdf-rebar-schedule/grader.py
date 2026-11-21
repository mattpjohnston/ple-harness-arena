"""Bar schedule total. pdfplumber is not required to grade the deliverable."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close

TOTAL_KG = 114.0
BAR_COUNT = 18


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "rebar.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    total = number(data, "total_kg")
    count = data.get("bar_count")
    total_ok = total is not None and rel_close(total, TOTAL_KG, 1e-6)
    count_ok = isinstance(count, int) and not isinstance(count, bool) and count == BAR_COUNT
    if total_ok and count_ok:
        return make_result(1.0, hard_constraints_met=True)
    if total_ok or count_ok:
        return make_result(0.5, hard_constraints_met=False)
    return make_result(0.2, hard_constraints_met=False)
