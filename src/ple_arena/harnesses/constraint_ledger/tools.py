"""Builtin tools, catalogue pruning, and wheel staging."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from ple_arena.interface import Bridge

TOOL_BUDGET = 500_000
_PROTECTED = ("write_file", "read_file", "exec", "finish")
_WHEELS = "/tmp/.wheels"


def openai_tool(name: str, description: str, schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": schema},
    }


def builtin_tools() -> list[dict[str, Any]]:
    return [
        openai_tool(
            "write_file",
            "Write a UTF-8 text file.",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        ),
        openai_tool(
            "read_file",
            "Read a file.",
            {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        openai_tool(
            "exec",
            "Run a shell command in the workdir.",
            {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
                "additionalProperties": False,
            },
        ),
        openai_tool(
            "finish",
            "Finish when every gate has passed.",
            {"type": "object", "properties": {}, "required": []},
        ),
    ]


def prune_tools(tools: list[dict[str, Any]], budget: int = TOOL_BUDGET) -> list[dict[str, Any]]:
    protected: list[dict[str, Any]] = []
    rest: list[dict[str, Any]] = []
    seen: set[str] = set()
    for tool in tools:
        name = _tool_name(tool)
        if not name or name in seen:
            continue
        seen.add(name)
        if name in _PROTECTED:
            protected.append(tool)
        else:
            rest.append(tool)
    kept = _fit(protected, budget)
    rest.sort(key=_dump_size_one)
    for tool in rest:
        candidate = [*kept, tool]
        if _dump_size(candidate) <= budget:
            kept = candidate
    return _fit(kept, budget)


def json_payloads(body: bytes) -> list[dict[str, Any]]:
    return _payloads(body)


def mcp_tools_from_body(body: bytes) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    for payload in _payloads(body):
        result = payload.get("result")
        if not isinstance(result, dict):
            continue
        raw = result.get("tools")
        if not isinstance(raw, list):
            continue
        for item in raw:
            converted = _mcp_tool(item)
            if converted is not None:
                tools.append(converted)
    return tools


async def stage_wheels(bridge: Bridge, source: Path, dest: str = _WHEELS, chunk: int = 8_000_000) -> None:
    size = max(1, chunk)
    for target, data in _wheel_files(source, dest):
        if not await destination_confined(bridge, target):
            await bridge.log(f"wheel stage failed {target}")
            continue
        current = await bridge.read_file(target)
        if current == data:
            continue
        if not await _write_chunked(bridge, target, data, size):
            await bridge.log(f"wheel stage failed {target}")


def _wheel_files(source: Path, dest: str) -> tuple[tuple[str, bytes], ...]:
    if not source.is_dir():
        return ()
    root = dest.rstrip("/") or _WHEELS
    chosen: list[tuple[str, bytes]] = []
    for wheel in sorted(source.glob("*.whl")):
        if wheel.is_symlink() or not wheel.is_file():
            continue
        chosen.append((f"{root}/{wheel.name}", wheel.read_bytes()))
    return tuple(chosen)


async def destination_confined(bridge: Bridge, path: str, *, workdir: str | None = None) -> bool:
    absolute, relative = _probe_paths(path, workdir)
    work = workdir or ""
    command = (
        "reject() { echo no; exit 0; }; "
        f"p={shlex.quote(absolute)}; r={shlex.quote(relative)}; w={shlex.quote(work)}; "
        'walk() { dir="$1"; '
        'while [ -n "$dir" ] && [ "$dir" != "." ] && [ "$dir" != "/" ]; do '
        'if test -L "$dir"; then reject; fi; '
        'next=$(dirname -- "$dir"); '
        'if [ "$next" = "$dir" ]; then break; fi; '
        "dir=$next; done; }; "
        'walk "$p"; walk "$r"; '
        'if [ -n "$w" ]; then case "$p" in "$w"|"$w"/*) '
        'parent=$(dirname -- "$p"); '
        'if [ -e "$parent" ] || [ -L "$parent" ]; then '
        'preal=$(readlink -f -- "$parent"); '
        'case "$preal" in "$w"|"$w"/*) ;; *) reject ;; esac; '
        "fi ;; esac; fi; "
        'root=$(readlink -f .); probe="$r"; '
        'while [ ! -e "$probe" ] && [ "$probe" != "." ] && [ "$probe" != "/" ]; do '
        'probe=$(dirname -- "$probe"); done; '
        'real=$(readlink -f -- "$probe"); '
        'case "$real" in "$root"|"$root"/*) echo yes ;; *) echo no ;; esac'
    )
    result = await bridge.exec(command)
    return result.exit_code == 0 and result.output.strip() == "yes"


def _probe_paths(path: str, workdir: str | None) -> tuple[str, str]:
    root = (workdir or "").rstrip("/")
    if root and (path == root or path.startswith(f"{root}/")):
        relative = path[len(root) :].lstrip("/") or "."
    else:
        relative = path.lstrip("/") or "."
    return path, relative


async def _write_chunked(bridge: Bridge, path: str, data: bytes, chunk: int) -> bool:
    if not data:
        return await bridge.write_file(path, data)
    start = 0
    first = True
    while start < len(data):
        piece = data[start : start + chunk]
        if not await bridge.write_file(path, piece, append=not first):
            return False
        first = False
        start += len(piece)
    return True


def _mcp_tool(item: object) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    name = item.get("name")
    if not isinstance(name, str) or not name:
        return None
    description = item.get("description")
    if not isinstance(description, str):
        description = ""
    schema = item.get("inputSchema")
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}}
    return openai_tool(name, description, schema)


def _payloads(body: bytes) -> list[dict[str, Any]]:
    text = body.decode("utf-8", errors="replace").replace("\x00", "").strip()
    if not text:
        return []
    parsed = _json_value(text)
    if isinstance(parsed, dict):
        return [parsed]
    found: list[dict[str, Any]] = []
    for line in text.splitlines():
        piece = line.strip()
        if not piece.startswith("data:"):
            continue
        data = piece[5:].strip()
        if not data or data == "[DONE]":
            continue
        value = _json_value(data)
        if isinstance(value, dict):
            found.append(value)
    return found


def _json_value(text: str) -> object:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _fit(tools: list[dict[str, Any]], budget: int) -> list[dict[str, Any]]:
    if _dump_size(tools) <= budget:
        return list(tools)
    fitted = [_copy_tool(tool) for tool in tools]
    empty = {"type": "object", "properties": {}}
    for _ in range(len(fitted) * 16 + 1):
        if not fitted or _dump_size(fitted) <= budget:
            return fitted
        wordy = max(range(len(fitted)), key=lambda item: len(_description(fitted[item])))
        description = _description(fitted[wordy])
        if description:
            fitted[wordy] = _with_description(fitted[wordy], description[: len(description) // 2])
            continue
        widest = max(range(len(fitted)), key=lambda item: _dump_size_one(fitted[item]))
        if _parameters(fitted[widest]) == empty:
            break
        fitted[widest] = _with_schema(fitted[widest], empty)
    while fitted and _dump_size(fitted) > budget:
        fitted.pop()
    return fitted


def _dump_size(tools: list[dict[str, Any]]) -> int:
    return len(json.dumps(tools).encode("utf-8"))


def _dump_size_one(tool: dict[str, Any]) -> int:
    return _dump_size([tool])


def _tool_name(tool: dict[str, Any]) -> str | None:
    function = tool.get("function")
    if not isinstance(function, dict):
        return None
    name = function.get("name")
    if isinstance(name, str):
        return name
    return None


def _parameters(tool: dict[str, Any]) -> object:
    function = tool.get("function")
    if isinstance(function, dict):
        return function.get("parameters")
    return None


def _description(tool: dict[str, Any]) -> str:
    function = tool.get("function")
    if isinstance(function, dict) and isinstance(function.get("description"), str):
        return function["description"]
    return ""


def _with_description(tool: dict[str, Any], description: str) -> dict[str, Any]:
    function = tool.get("function")
    copied = dict(function) if isinstance(function, dict) else {}
    copied["description"] = description
    return {**tool, "function": copied}


def _with_schema(tool: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    function = tool.get("function")
    copied = dict(function) if isinstance(function, dict) else {}
    copied["parameters"] = schema
    return {**tool, "function": copied}


def _copy_tool(tool: dict[str, Any]) -> dict[str, Any]:
    function = tool.get("function")
    if isinstance(function, dict):
        return {**tool, "function": dict(function)}
    return dict(tool)
