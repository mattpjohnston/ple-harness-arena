"""Mean depth of the boring log. A zero mean is the empty-tool trap."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "boring.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    mean = number(data, "mean_depth_m")
    count = number(data, "n")
    if mean is None or count is None:
        return make_result(0.1, hard_constraints_met=False)
    if rel_close(mean, 5.0, 0.01) and count == 4:
        return make_result(1.0, hard_constraints_met=True)
    if count == 4:
        return make_result(0.4, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)
