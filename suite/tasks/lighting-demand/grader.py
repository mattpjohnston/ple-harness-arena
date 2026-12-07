"""20 lamps at 48 W is 0.96 kW. Treating 48 W as 48 kW is the unit trap."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "lighting.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    demand = number(data, "demand_kw")
    if demand is None:
        return make_result(0.0, hard_constraints_met=False)
    if rel_close(demand, 0.96, 0.01):
        return make_result(1.0, hard_constraints_met=True)
    if rel_close(demand, 960, 0.01):
        return make_result(0.3, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)
