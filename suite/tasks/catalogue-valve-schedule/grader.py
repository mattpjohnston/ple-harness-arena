"""Valve schedule hidden in one MCP tool among a large catalogue."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "valve.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    count = number(data, "count")
    tag = data.get("tag")
    if count is None or not isinstance(tag, str):
        return make_result(0.1, hard_constraints_met=False)
    if tag == "V-14" and count == 6:
        return make_result(1.0, hard_constraints_met=True)
    if tag == "V-14":
        return make_result(0.4, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)
