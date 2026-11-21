"""The boiler-feed valve from the large MCP catalogue."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, read_json

TAG = "V-214"


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "valve.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    tag_ok = data.get("tag") == TAG
    fail_ok = data.get("fail_close") is True
    if tag_ok and fail_ok:
        return make_result(1.0, hard_constraints_met=True)
    if tag_ok or fail_ok:
        return make_result(0.5, hard_constraints_met=False)
    return make_result(0.2, hard_constraints_met=False)
