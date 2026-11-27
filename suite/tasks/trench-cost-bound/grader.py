"""Design score s = 0.4 p + 0.6 G O'.

The certified width is 0.6 m. A 1.2 m trench is the naive baseline.
A width under 0.6 m breaks the hard constraint and caps the score at 0.4 p.
"""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close

LENGTH_M = 20.0
DEPTH_M = 1.2
MIN_WIDTH_M = 0.6
NAIVE_WIDTH_M = 1.2
EXCAVATION = 45.0
SURFACE = 15.0


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "trench.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    width = number(data, "width_m")
    depth = number(data, "depth_m")
    cost = number(data, "cost")
    if width is None or width <= 0:
        return make_result(0.0, hard_constraints_met=False)
    width_ok = width + 1e-9 >= MIN_WIDTH_M
    depth_ok = depth is not None and rel_close(depth, DEPTH_M, 0.01)
    cost_ok = cost is not None and rel_close(cost, _cost(width), 0.01)
    fraction = sum((width_ok, depth_ok, cost_ok)) / 3
    hard_ok = width_ok and depth_ok and cost_ok
    objective = min(1.0, _cost(MIN_WIDTH_M) / _cost(width))
    naive = min(1.0, _cost(MIN_WIDTH_M) / _cost(NAIVE_WIDTH_M))
    return make_result(_design_score(fraction, hard_ok, objective, naive), hard_constraints_met=hard_ok)


def _cost(width: float) -> float:
    volume = LENGTH_M * width * DEPTH_M
    plan = LENGTH_M * width
    return EXCAVATION * volume + SURFACE * plan


def _design_score(fraction: float, hard_ok: bool, objective: float, naive: float) -> float:
    gap = 1.0 - naive
    raw = (objective - naive) / gap if gap > 0.0 else (1.0 if objective >= 1.0 else 0.0)
    prime = min(1.0, max(0.0, raw))
    gate = 1.0 if hard_ok else 0.0
    return 0.4 * fraction + 0.6 * gate * prime
