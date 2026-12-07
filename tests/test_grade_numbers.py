import json
from pathlib import Path

import pytest

from ple_arena.grade_numbers import finite_float
from ple_arena.lint_grade_numbers import findings_in_source, findings_in_tree
from ple_arena.suite.grading import load_grader, number

_OLD_NUMBER = """
import math
from typing import Any

def number(data: dict[str, Any], key: str) -> float | None:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    value = float(value)
    if not math.isfinite(value):
        return None
    return value
"""

_FIXED_NUMBER = """
import math
from typing import Any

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
"""


def test_an_integer_past_the_float_range_is_not_a_number() -> None:
    assert finite_float(10**400) is None
    assert finite_float(-(10**400)) is None


def test_non_finite_and_non_numbers_are_rejected() -> None:
    assert finite_float(True) is None
    assert finite_float(False) is None
    assert finite_float("3") is None
    assert finite_float(None) is None
    assert finite_float(float("nan")) is None
    assert finite_float(float("inf")) is None
    assert finite_float(0) == 0.0
    assert finite_float(1) == 1.0
    assert finite_float(1.5) == 1.5


def test_the_old_number_function_raises_and_the_lint_rejects_it() -> None:
    namespace: dict[str, object] = {}
    exec(_OLD_NUMBER, namespace)
    number = namespace["number"]
    assert callable(number)
    with pytest.raises(OverflowError):
        number({"area_mm2": 10**400}, "area_mm2")
    bad = findings_in_source(_OLD_NUMBER, path="design_score.py")
    assert len(bad) == 1
    assert "finite_float" in bad[0]
    assert findings_in_source(_FIXED_NUMBER, path="design_score.py") == []
    assert finite_float(10**400) is None


def test_grading_treats_an_overflowing_integer_as_no_number(tmp_path: Path) -> None:
    assert number({"area_m2": 10**400}, "area_m2") is None
    (tmp_path / "pad.json").write_text(json.dumps({"area_m2": 10**400}), encoding="utf-8")
    root = Path(__file__).parents[1]
    graded = load_grader(root / "suite" / "tasks" / "missing-shapely")(tmp_path)
    assert graded.score == 0
    assert graded.hard_constraints_met is False


def test_the_repo_sources_pass() -> None:
    root = Path(__file__).parents[1]
    assert findings_in_tree(root) == []
