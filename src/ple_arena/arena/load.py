from __future__ import annotations

import importlib
import importlib.util
import json
from collections.abc import Callable
from pathlib import Path
from typing import cast

from ple_arena.arena.types import ArenaTask, TaskGrade
from ple_arena.interface import Harness, Limits, TaskMessage


def load_harness(name: str) -> Harness:
    if not name.isidentifier():
        raise ValueError(f"not a harness name: {name}")
    module = importlib.import_module(f"ple_arena.harnesses.{name}")
    harness = getattr(module, "HARNESS", None)
    if not isinstance(harness, Harness):
        raise TypeError(f"{name} has no HARNESS")
    return harness


def load_tasks(suite_root: Path) -> list[ArenaTask]:
    tasks_dir = suite_root / "tasks"
    if not tasks_dir.is_dir():
        return []
    loaded: list[ArenaTask] = []
    for task_dir in sorted(path for path in tasks_dir.iterdir() if path.is_dir()):
        task = _load_task(task_dir)
        if task is not None:
            loaded.append(task)
    return loaded


def _load_task(task_dir: Path) -> ArenaTask | None:
    spec_path = task_dir / "task.json"
    grader_path = task_dir / "grader.py"
    if not spec_path.is_file() and not grader_path.is_file():
        return None
    if not spec_path.is_file() or not grader_path.is_file():
        raise ValueError(f"{task_dir.name} needs task.json and grader.py")
    raw = json.loads(spec_path.read_text())
    if not isinstance(raw, dict):
        raise ValueError(f"{task_dir.name} task.json must be an object")
    task_id = raw.get("id")
    instruction = raw.get("instruction")
    if not isinstance(task_id, str) or not isinstance(instruction, str):
        raise ValueError(f"{task_dir.name} needs string id and instruction")
    grade = _load_grader(grader_path, task_id)
    return ArenaTask(
        id=task_id,
        message=TaskMessage(instruction=instruction, limits=_limits(raw.get("limits"))),
        grade=grade,
    )


def _limits(raw: object) -> Limits:
    if raw is None:
        return Limits()
    if not isinstance(raw, dict):
        raise ValueError("limits must be an object")
    return Limits(
        agent_timeout_sec=_timeout(raw),
        exec_timeout_sec=_int_field(raw, "exec_timeout_sec", 600),
        max_output_bytes=_int_field(raw, "max_output_bytes", 100_000),
        max_write_bytes=_int_field(raw, "max_write_bytes", 10_000_000),
    )


def _timeout(raw: dict[str, object]) -> int | None:
    if "agent_timeout_sec" not in raw:
        return 21600
    value = raw["agent_timeout_sec"]
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("agent_timeout_sec must be an int")
    return value


def _int_field(raw: dict[str, object], key: str, default: int) -> int:
    if key not in raw:
        return default
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{key} must be an int")
    return value


def _load_grader(path: Path, task_id: str) -> Callable[[Path], TaskGrade]:
    safe = "".join(char if char.isalnum() else "_" for char in task_id)
    spec = importlib.util.spec_from_file_location(f"ple_arena_suite_{safe}", path)
    if spec is None or spec.loader is None:
        raise ValueError(f"cannot load grader for {task_id}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    grade_fn = getattr(module, "grade", None)
    if not callable(grade_fn):
        raise TypeError(f"{task_id} grader.py must define grade(workdir)")

    def grade(workdir: Path) -> TaskGrade:
        return adapt_grade(grade_fn(workdir))

    return grade


def adapt_grade(raw: object) -> TaskGrade:
    if isinstance(raw, TaskGrade):
        return raw
    sealed, objective = _grade_fields(raw, "sealed", "objective")
    if sealed is None:
        sealed, objective = _grade_fields(raw, "hard_constraints_met", "score")
    if not isinstance(sealed, bool) or not isinstance(objective, int | float) or isinstance(objective, bool):
        raise TypeError("grader must return sealed and objective")
    return TaskGrade(sealed, float(objective))


def _grade_fields(raw: object, sealed_name: str, objective_name: str) -> tuple[object, object]:
    return getattr(raw, sealed_name, None), getattr(raw, objective_name, None)


def import_callable(spec: str) -> Callable[..., object]:
    module_name, separator, attr = spec.partition(":")
    if separator == "" or module_name == "" or attr == "":
        raise ValueError("expected module:callable")
    module = importlib.import_module(module_name)
    factory = getattr(module, attr)
    if not callable(factory):
        raise TypeError(f"{spec} is not callable")
    return cast("Callable[..., object]", factory)
