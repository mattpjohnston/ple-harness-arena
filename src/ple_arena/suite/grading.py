"""Score type shared by every synthetic grader."""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class GradeResult:
    """A deterministic task score. `score` is in the closed interval from 0 to 1."""

    score: float
    hard_constraints_met: bool


def make_result(score: float, *, hard_constraints_met: bool) -> GradeResult:
    clipped = min(1.0, max(0.0, float(score)))
    return GradeResult(score=clipped, hard_constraints_met=hard_constraints_met)


def read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def number(data: dict[str, Any], key: str) -> float | None:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def rel_close(actual: float, expected: float, tol: float) -> bool:
    scale = max(abs(expected), 1e-12)
    return abs(actual - expected) <= tol * scale


_Graders = dict[Path, Callable[[Path], GradeResult]]
_GRADERS: _Graders = {}


def load_grader(task_root: Path) -> Callable[[Path], GradeResult]:
    """Load `grader.py` from the suite tree. The sandbox never receives this file."""
    path = (task_root / "grader.py").resolve()
    cached = _GRADERS.get(path)
    if cached is not None:
        return cached
    name = f"ple_suite_{task_root.name.replace('-', '_')}"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        msg = f"cannot load grader at {path}"
        raise ImportError(msg)
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve string annotations through sys.modules.
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    grade = module.grade
    if not callable(grade):
        msg = f"{path} does not define grade()"
        raise TypeError(msg)
    _GRADERS[path] = grade
    return grade
