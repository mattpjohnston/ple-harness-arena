from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROSTER = (
    "naive",
    "tree_search",
    "dual_check",
    "time_budget",
    "diagnostics",
    "self_critic",
    "grok_hybrid",
    "gen2_fusion",
)
ABLATION = "gen2_fusion-off-critic"
ABLATION_OFF = "critic"
ABLATION_HARNESS = "gen2_fusion"
REQUIRED = (*ROSTER, ABLATION)
_NAME = re.compile(r"^w3-(?P<name>.+)-20\.json$")


@dataclass(frozen=True)
class TaskScore:
    id: str
    score: float
    input_tokens: int
    output_tokens: int
    error: str | None


@dataclass(frozen=True)
class RunRecord:
    name: str
    harness: str
    commit: str
    model: str
    mean_score: float
    input_tokens: int
    output_tokens: int
    source: str
    tasks: tuple[TaskScore, ...]
    off: str | None


@dataclass(frozen=True)
class Scoreboard:
    task_ids: tuple[str, ...]
    rows: tuple[RunRecord, ...]


def load_scoreboard(paths: Sequence[Path], task_ids: Sequence[str]) -> Scoreboard:
    if not task_ids:
        msg = "the suite has no tasks"
        raise ValueError(msg)
    found: dict[str, RunRecord] = {}
    for path in paths:
        record = _load_run(path, task_ids)
        if record.name in found:
            msg = f"duplicate scoreboard row {record.name}"
            raise ValueError(msg)
        found[record.name] = record
    missing = [name for name in REQUIRED if name not in found]
    if missing:
        msg = "missing scoreboard row " + ", ".join(missing)
        raise ValueError(msg)
    ordered = tuple(found[name] for name in REQUIRED)
    extras = tuple(found[name] for name in sorted(found) if name not in REQUIRED)
    rows = ordered + extras
    _check_order(rows)
    return Scoreboard(task_ids=tuple(task_ids), rows=rows)


def render_markdown(board: Scoreboard) -> str:
    lines = [
        "# Scripted scoreboard",
        "",
        "Each row is one scripted run of the synthetic suite.",
        "mean_score is the mean of the task scores, rounded to 6 decimal places.",
        "input_tokens and output_tokens are the sums of the task counts in that run.",
        "These means are not the ple-bench.com hidden-set band.",
        "",
        "| name | mean_score | input_tokens | output_tokens | harness | commit |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in board.rows:
        cells = (
            row.name,
            f"{row.mean_score:.6f}",
            str(row.input_tokens),
            str(row.output_tokens),
            row.harness,
            row.commit,
        )
        lines.append("| " + " | ".join(cells) + " |")
    by_name = {row.name: row for row in board.rows}
    fusion = by_name["gen2_fusion"].mean_score
    hybrid = by_name["grok_hybrid"].mean_score
    ablated = by_name[ABLATION].mean_score
    lines.extend(
        [
            "",
            f"gen2_fusion mean_score {fusion:.6f} is above grok_hybrid {hybrid:.6f}.",
            f"{ABLATION} mean_score {ablated:.6f} is below gen2_fusion {fusion:.6f}.",
            "",
            "## Task scores",
            "",
            "| task | " + " | ".join(row.name for row in board.rows) + " |",
            "| --- | " + " | ".join("---" for _ in board.rows) + " |",
        ]
    )
    for index, task_id in enumerate(board.task_ids):
        scores = [f"{row.tasks[index].score:.6f}" for row in board.rows]
        lines.append("| " + task_id + " | " + " | ".join(scores) + " |")
    lines.append("")
    return "\n".join(lines)


def render_json(board: Scoreboard) -> str:
    payload = {
        "model": "scripted",
        "task_count": len(board.task_ids),
        "task_ids": list(board.task_ids),
        "rows": [_row_json(row) for row in board.rows],
    }
    return json.dumps(payload, indent=2) + "\n"


def write_scoreboard(paths: Sequence[Path], task_ids: Sequence[str], md_path: Path, json_path: Path) -> Scoreboard:
    board = load_scoreboard(paths, task_ids)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(render_markdown(board), encoding="utf-8")
    json_path.write_text(render_json(board), encoding="utf-8")
    return board


def _check_order(rows: Sequence[RunRecord]) -> None:
    by_name = {row.name: row for row in rows}
    fusion = by_name["gen2_fusion"].mean_score
    hybrid = by_name["grok_hybrid"].mean_score
    ablated = by_name[ABLATION].mean_score
    if fusion <= hybrid:
        msg = f"gen2_fusion mean_score {fusion:.6f} is not above grok_hybrid {hybrid:.6f}"
        raise ValueError(msg)
    if ablated >= fusion:
        msg = f"{ABLATION} mean_score {ablated:.6f} is not below gen2_fusion {fusion:.6f}"
        raise ValueError(msg)


def _load_run(path: Path, task_ids: Sequence[str]) -> RunRecord:
    match = _NAME.fullmatch(path.name)
    if match is None:
        msg = f"{path.name} must be named w3-<name>-20.json"
        raise ValueError(msg)
    name = match.group("name")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        msg = f"{path.name} is not an object"
        raise ValueError(msg)
    data = raw
    tasks = _tasks(data, path, task_ids)
    computed = round(sum(task.score for task in tasks) / len(tasks), 6)
    stated = _number(data.get("mean_score"), f"{path.name} mean_score")
    if round(stated, 6) != computed:
        msg = f"{path.name} mean_score {stated} does not match the task scores ({computed:.6f})"
        raise ValueError(msg)
    if data.get("model") != "scripted":
        msg = f"{path.name} model must be scripted"
        raise ValueError(msg)
    _check_gen2_off(data, path, name)
    harness = data.get("harness")
    if not isinstance(harness, str) or not harness:
        msg = f"{path.name} harness must be a name"
        raise ValueError(msg)
    expected = _expected_harness(name)
    if expected is not None and harness != expected:
        msg = f"{path.name} harness is {harness}, expected {expected}"
        raise ValueError(msg)
    commit = data.get("commit")
    if not isinstance(commit, str) or not commit:
        msg = f"{path.name} commit must be a string"
        raise ValueError(msg)
    return RunRecord(
        name=name,
        harness=harness,
        commit=commit,
        model="scripted",
        mean_score=computed,
        input_tokens=sum(task.input_tokens for task in tasks),
        output_tokens=sum(task.output_tokens for task in tasks),
        source=_display_path(path),
        tasks=tasks,
        off=ABLATION_OFF if name == ABLATION else None,
    )


def _check_gen2_off(data: Mapping[str, Any], path: Path, name: str) -> None:
    if "gen2_off" not in data:
        return
    raw_off = data["gen2_off"]
    if not isinstance(raw_off, str) or not raw_off.strip():
        msg = f"{path.name} gen2_off must be a name"
        raise ValueError(msg)
    wanted = ABLATION_OFF if name == ABLATION else None
    if raw_off != wanted:
        msg = f"{path.name} gen2_off is {raw_off}"
        raise ValueError(msg)


def _expected_harness(name: str) -> str | None:
    if name in ROSTER:
        return name
    if name == ABLATION:
        return ABLATION_HARNESS
    return None


def _tasks(data: Mapping[str, Any], path: Path, task_ids: Sequence[str]) -> tuple[TaskScore, ...]:
    raw_tasks = data.get("tasks")
    if not isinstance(raw_tasks, list):
        msg = f"{path.name} tasks must be a list"
        raise ValueError(msg)
    parsed: list[TaskScore] = []
    seen: set[str] = set()
    for item in raw_tasks:
        if not isinstance(item, dict):
            msg = f"{path.name} has a task that is not an object"
            raise ValueError(msg)
        task_id = item.get("id")
        if not isinstance(task_id, str) or not task_id:
            msg = f"{path.name} has a task with no id"
            raise ValueError(msg)
        if task_id in seen:
            msg = f"{path.name} repeats {task_id}"
            raise ValueError(msg)
        seen.add(task_id)
        error = item.get("error")
        if error is not None and not isinstance(error, str):
            msg = f"{path.name} {task_id} error must be a string or null"
            raise ValueError(msg)
        parsed.append(
            TaskScore(
                id=task_id,
                score=_number(item.get("score"), f"{path.name} {task_id} score"),
                input_tokens=_token(item.get("input_tokens"), f"{path.name} {task_id} input_tokens"),
                output_tokens=_token(item.get("output_tokens"), f"{path.name} {task_id} output_tokens"),
                error=error,
            )
        )
    want = set(task_ids)
    if seen != want:
        missing = ", ".join(sorted(want - seen)) or "-"
        extra = ", ".join(sorted(seen - want)) or "-"
        msg = f"{path.name} tasks do not match the suite. missing: {missing}. extra: {extra}"
        raise ValueError(msg)
    by_id = {task.id: task for task in parsed}
    return tuple(by_id[task_id] for task_id in task_ids)


def _row_json(row: RunRecord) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": row.name,
        "harness": row.harness,
        "commit": row.commit,
        "model": row.model,
        "mean_score": row.mean_score,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "source": row.source,
        "tasks": [
            {
                "id": task.id,
                "score": task.score,
                "input_tokens": task.input_tokens,
                "output_tokens": task.output_tokens,
                "error": task.error,
            }
            for task in row.tasks
        ],
    }
    if row.off is not None:
        payload["off"] = row.off
    return payload


def _display_path(path: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        msg = f"{label} must be a number"
        raise ValueError(msg)
    return float(value)


def _token(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        msg = f"{label} must be a non-negative int"
        raise ValueError(msg)
    return value
