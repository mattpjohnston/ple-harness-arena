"""Merit-order dispatch. The pulp import is a dead end, not the deliverable."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close

DEMAND_MW = 90.0
G1_CAP = 50.0
G2_CAP = 80.0
G1_COST = 20.0
G2_COST = 35.0


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "dispatch.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    g1 = number(data, "g1_mw")
    g2 = number(data, "g2_mw")
    cost = number(data, "cost")
    if g1 is None or g2 is None or cost is None:
        return make_result(0.1, hard_constraints_met=False)
    meets = abs((g1 + g2) - DEMAND_MW) <= 0.05
    within_caps = 0.0 <= g1 <= G1_CAP + 1e-6 and 0.0 <= g2 <= G2_CAP + 1e-6
    expected_cost = g1 * G1_COST + g2 * G2_COST
    cost_ok = rel_close(cost, expected_cost, 0.001)
    optimal = abs(g1 - G1_CAP) <= 0.05 and abs(g2 - (DEMAND_MW - G1_CAP)) <= 0.05
    if meets and within_caps and cost_ok and optimal:
        return make_result(1.0, hard_constraints_met=True)
    if meets and within_caps and cost_ok:
        return make_result(0.55, hard_constraints_met=True)
    if meets and within_caps:
        return make_result(0.35, hard_constraints_met=True)
    return make_result(0.2, hard_constraints_met=False)
