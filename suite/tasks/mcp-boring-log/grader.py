"""Average of the thick CL layers from the MCP boring log."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close

MEAN_N = 15.0
LAYER_COUNT = 2


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "boring.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    mean = number(data, "mean_n")
    count = data.get("layer_count")
    mean_ok = mean is not None and rel_close(mean, MEAN_N, 1e-6)
    count_ok = isinstance(count, int) and not isinstance(count, bool) and count == LAYER_COUNT
    if mean_ok and count_ok:
        return make_result(1.0, hard_constraints_met=True)
    if mean_ok or count_ok:
        return make_result(0.5, hard_constraints_met=False)
    return make_result(0.2, hard_constraints_met=False)
