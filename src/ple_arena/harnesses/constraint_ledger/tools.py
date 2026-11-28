"""Builtin tools, catalogue pruning, and wheel staging."""

from __future__ import annotations

import json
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
        if name in _PROTECTED and name not in seen:
            protected.append(tool)
            seen.add(name)
            continue
        if name in _PROTECTED:
            continue
        rest.append(tool)
    kept = _fit(protected, budget)
    for tool in rest:
        candidate = [*kept, tool]
        if _dump_size(candidate) <= budget:
            kept = candidate
    return kept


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


async def stage_wheels(bridge: Bridge, source: Path, dest: str = _WHEELS) -> None:
    for target, data in _wheel_files(source, dest):
        current = await bridge.read_file(target)
        if current == data:
            continue
        await bridge.write_file(target, data)


def _wheel_files(source: Path, dest: str) -> tuple[tuple[str, bytes], ...]:
    if not source.is_dir():
        return ()
    root = dest.rstrip("/") or _WHEELS
    return tuple((f"{root}/{wheel.name}", wheel.read_bytes()) for wheel in sorted(source.glob("*.whl")))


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
    text = body.decode("utf-8", errors="replace").strip()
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
    for _ in range(64):
        if _dump_size(fitted) <= budget:
            return fitted
        index = max(range(len(fitted)), key=lambda item: len(_description(fitted[item])))
        description = _description(fitted[index])
        if not description:
            return fitted
        fitted[index] = _with_description(fitted[index], description[: len(description) // 2])
    return fitted


def _dump_size(tools: list[dict[str, Any]]) -> int:
    return len(json.dumps(tools).encode("utf-8"))


def _tool_name(tool: dict[str, Any]) -> str | None:
    function = tool.get("function")
    if not isinstance(function, dict):
        return None
    name = function.get("name")
    if isinstance(name, str):
        return name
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


def _copy_tool(tool: dict[str, Any]) -> dict[str, Any]:
    function = tool.get("function")
    if isinstance(function, dict):
        return {**tool, "function": dict(function)}
    return dict(tool)
