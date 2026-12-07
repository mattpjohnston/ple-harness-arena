"""Parse `suite/tasks/<id>/task.json` into a typed spec."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from ple_arena.interface import Limits, McpServer

DISCIPLINES = frozenset({"structural", "civil", "electrical", "mechanical"})
GRADING_MODES = frozenset({"checks", "design"})


@dataclass(frozen=True)
class TaskSpec:
    id: str
    discipline: str
    instruction: str
    limits: Limits
    deliverables: tuple[str, ...]
    grading: str
    root: Path
    mcp_servers: tuple[McpServer, ...] = ()


def suite_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "suite" / "tasks"
        if candidate.is_dir():
            return candidate.parent
    msg = "suite/tasks not found"
    raise FileNotFoundError(msg)


def discover_tasks(root: Path | None = None) -> list[TaskSpec]:
    suite = root if root is not None else suite_root()
    specs = [load_task(path) for path in sorted((suite / "tasks").glob("*/task.json"))]
    if not specs:
        msg = f"no tasks under {suite / 'tasks'}"
        raise FileNotFoundError(msg)
    return specs


def load_task(path: Path) -> TaskSpec:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        msg = f"{path} is not an object"
        raise ValueError(msg)
    data = cast("dict[str, Any]", raw)
    task_id = _text(data, "id", path)
    if task_id != path.parent.name:
        msg = f"{path} id {task_id} does not match its folder"
        raise ValueError(msg)
    discipline = _text(data, "discipline", path)
    if discipline not in DISCIPLINES:
        msg = f"{path} discipline {discipline} is not one of {sorted(DISCIPLINES)}"
        raise ValueError(msg)
    grading = _text(data, "grading", path)
    if grading not in GRADING_MODES:
        msg = f"{path} grading {grading} is not checks or design"
        raise ValueError(msg)
    deliverables = data.get("deliverables")
    if (
        not isinstance(deliverables, list)
        or not deliverables
        or not all(isinstance(item, str) for item in deliverables)
    ):
        msg = f"{path} deliverables must be a non-empty list of paths"
        raise ValueError(msg)
    return TaskSpec(
        id=task_id,
        discipline=discipline,
        instruction=_text(data, "instruction", path),
        limits=_limits(data.get("limits"), path),
        deliverables=tuple(deliverables),
        grading=grading,
        root=path.parent,
        mcp_servers=_mcp_servers(data.get("mcp_servers"), path),
    )


def _text(data: dict[str, Any], key: str, path: Path) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        msg = f"{path} field {key} must be a non-empty string"
        raise ValueError(msg)
    return value


def _mcp_servers(raw: object, path: Path) -> tuple[McpServer, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        msg = f"{path} mcp_servers must be a list"
        raise ValueError(msg)
    servers: list[McpServer] = []
    for item in raw:
        if not isinstance(item, dict):
            msg = f"{path} mcp server must be an object"
            raise ValueError(msg)
        name = item.get("name")
        url = item.get("url")
        transport = item.get("transport", "streamable-http")
        if not isinstance(name, str) or not name or not isinstance(url, str) or not url:
            msg = f"{path} mcp server needs a name and a url"
            raise ValueError(msg)
        if not isinstance(transport, str) or not transport:
            msg = f"{path} mcp transport must be a string"
            raise ValueError(msg)
        servers.append(McpServer(name=name, url=url, transport=transport))
    return tuple(servers)


def _limits(raw: object, path: Path) -> Limits:
    if not isinstance(raw, dict):
        msg = f"{path} limits must be an object"
        raise ValueError(msg)
    base = Limits()
    timeout = raw.get("agent_timeout_sec", base.agent_timeout_sec)
    if not isinstance(timeout, int):
        msg = f"{path} agent_timeout_sec must be an int"
        raise ValueError(msg)
    exec_timeout = raw.get("exec_timeout_sec", base.exec_timeout_sec)
    max_output = raw.get("max_output_bytes", base.max_output_bytes)
    max_write = raw.get("max_write_bytes", base.max_write_bytes)
    if not all(isinstance(item, int) for item in (exec_timeout, max_output, max_write)):
        msg = f"{path} limit fields must be ints"
        raise ValueError(msg)
    return Limits(
        agent_timeout_sec=timeout,
        exec_timeout_sec=exec_timeout,
        max_output_bytes=max_output,
        max_write_bytes=max_write,
    )
