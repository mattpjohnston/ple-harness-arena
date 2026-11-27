"""Design score s = 0.4 p + 0.6 G O'.

Power falls as head falls, so 18 m is the certified point. 22 m is the naive baseline.
A head outside 18 m to 22 m breaks the hard constraint.
"""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close

FLOW = 0.02
ETA = 0.75
GRAVITY = 9.81
HEAD_MIN = 18.0
HEAD_MAX = 22.0


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "duty.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    head = number(data, "head_m")
    power = number(data, "power_kw")
    if head is None or head <= 0:
        return make_result(0.0, hard_constraints_met=False)
    in_band = HEAD_MIN - 1e-9 <= head <= HEAD_MAX + 1e-9
    power_ok = power is not None and rel_close(power, _power(head), 0.01)
    fraction = sum((in_band, power_ok)) / 2
    objective = min(1.0, HEAD_MIN / head)
    naive = min(1.0, HEAD_MIN / HEAD_MAX)
    return make_result(
        _design_score(fraction, in_band and power_ok, objective, naive), hard_constraints_met=in_band and power_ok
    )


def _power(head: float) -> float:
    return 1000.0 * GRAVITY * FLOW * head / (ETA * 1000.0)


def _design_score(fraction: float, hard_ok: bool, objective: float, naive: float) -> float:
    gap = 1.0 - naive
    raw = (objective - naive) / gap if gap > 0.0 else (1.0 if objective >= 1.0 else 0.0)
    prime = min(1.0, max(0.0, raw))
    gate = 1.0 if hard_ok else 0.0
    return 0.4 * fraction + 0.6 * gate * prime
