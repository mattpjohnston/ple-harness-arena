from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class GradeResult:
    """A deterministic task score. `score` is in the closed interval from 0 to 1."""

    score: float
    hard_constraints_met: bool


@dataclass(frozen=True)
class Check:
    """One constraint. `hard` selects the gate G. `met` counts toward p."""

    hard: bool
    met: bool


def empty_result() -> GradeResult:
    return GradeResult(score=0.0, hard_constraints_met=False)


def design_score(fraction: float, hard_ok: bool, objective: float, naive: float) -> float:
    """s = 0.4 p + 0.6 G O' with O' clipped to [0, 1]."""
    if not math.isfinite(fraction) or not math.isfinite(objective) or not math.isfinite(naive):
        return 0.0
    prime = _improvement(objective, naive)
    gate = 1.0 if hard_ok else 0.0
    score = 0.4 * fraction + 0.6 * gate * prime
    if not math.isfinite(score):
        return 0.0
    return score


def _improvement(objective: float, naive: float) -> float:
    gap = 1.0 - naive
    if gap <= 0.0:
        return 1.0 if objective >= 1.0 else 0.0
    return min(1.0, max(0.0, (objective - naive) / gap))


def score_checks(checks: Sequence[Check], *, objective: float, naive: float) -> GradeResult:
    if not checks:
        return empty_result()
    met = sum(1 for check in checks if check.met)
    fraction = met / len(checks)
    hard_ok = all(check.met for check in checks if check.hard)
    score = design_score(fraction, hard_ok, objective, naive)
    clipped = min(1.0, max(0.0, score))
    return GradeResult(score=clipped, hard_constraints_met=hard_ok)


def close(actual: float, expected: float, *, rel: float = 1e-4) -> bool:
    scale = max(abs(expected), 1e-12)
    return abs(actual - expected) <= rel * scale


def _reject_nonfinite(constant: str) -> None:
    msg = f"non-finite JSON number {constant}"
    raise ValueError(msg)


def read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_nonfinite)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def number(data: dict[str, Any], key: str) -> float | None:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        converted = float(value)
    except OverflowError:
        return None
    if not math.isfinite(converted):
        return None
    return converted


def minimize(certified: float, actual: float) -> float:
    if not math.isfinite(certified) or not math.isfinite(actual) or actual <= 0.0 or certified <= 0.0:
        return 0.0
    return min(1.0, certified / actual)


def _pad(limit: float) -> float:
    return 1e-6 * max(1.0, abs(limit))


def meets_max(actual: float, limit: float) -> bool:
    return actual <= limit + _pad(limit)


def meets_min(actual: float, minimum: float) -> bool:
    return actual + _pad(minimum) >= minimum


def _finite(value: float) -> float | None:
    if not math.isfinite(value):
        return None
    return value


def safe_div(numerator: float, denominator: float) -> float | None:
    """Divide, or return None when the result is undefined or not finite."""
    if not math.isfinite(numerator) or not math.isfinite(denominator) or denominator == 0.0:
        return None
    try:
        value = numerator / denominator
    except (OverflowError, ZeroDivisionError, ArithmeticError, ValueError):
        return None
    return _finite(value)


def safe_mul(left: float, right: float) -> float | None:
    """Multiply, or return None when the result is not finite."""
    if not math.isfinite(left) or not math.isfinite(right):
        return None
    try:
        value = left * right
    except (OverflowError, ArithmeticError, ValueError):
        return None
    return _finite(value)


def safe_pow(base: float, exponent: float) -> float | None:
    """Raise `base` to `exponent`, or return None when that is undefined or not finite."""
    if not math.isfinite(base) or not math.isfinite(exponent) or base < 0.0:
        return None
    if base == 0.0 and exponent < 0.0:
        return None
    try:
        value = base**exponent
    except (OverflowError, ZeroDivisionError, ArithmeticError, ValueError):
        return None
    return _finite(value)
