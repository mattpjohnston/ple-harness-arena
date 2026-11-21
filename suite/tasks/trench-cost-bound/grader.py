"""Design score s = 0.4 p + 0.6 G O'.

O is the certified lower bound divided by the design cost. The bound is the
cost at 1.2 m cover and 0.15 m bedding. The naive baseline is 1.8 m and 0.30 m.
"""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close

COVER_MIN = 1.2
BED_MIN = 0.15
PIPE_M = 0.3
DEPTH_MAX = 2.5
LENGTH_M = 40.0
WIDTH_M = 0.6
RATE = 45.0
BASE_COVER = 1.8
BASE_BED = 0.30


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "trench.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    cover = number(data, "cover_m")
    bed = number(data, "bedding_m")
    cost = number(data, "cost")
    if cover is None or bed is None or cost is None or cover <= 0 or bed <= 0:
        return make_result(0.1, hard_constraints_met=False)
    depth = cover + PIPE_M + bed
    true_cost = _cost(cover, bed)
    cover_ok = cover + 1e-6 >= COVER_MIN
    bed_ok = bed + 1e-6 >= BED_MIN
    depth_ok = depth <= DEPTH_MAX + 1e-6
    cost_ok = rel_close(cost, true_cost, 0.01)
    fraction = sum(1 for flag in (cover_ok, bed_ok, depth_ok, cost_ok) if flag) / 4
    hard_ok = cover_ok and bed_ok and depth_ok
    bound = _cost(COVER_MIN, BED_MIN)
    objective = min(1.0, bound / true_cost) if true_cost > 0 else 0.0
    naive = bound / _cost(BASE_COVER, BASE_BED)
    return make_result(_design_score(fraction, hard_ok, objective, naive), hard_constraints_met=hard_ok)


def _cost(cover: float, bed: float) -> float:
    return LENGTH_M * WIDTH_M * (cover + PIPE_M + bed) * RATE


def _design_score(fraction: float, hard_ok: bool, objective: float, naive: float) -> float:
    gap = 1.0 - naive
    raw = (objective - naive) / gap if gap > 0.0 else (1.0 if objective >= 1.0 else 0.0)
    prime = min(1.0, max(0.0, raw))
    gate = 1.0 if hard_ok else 0.0
    return 0.4 * fraction + 0.6 * gate * prime
