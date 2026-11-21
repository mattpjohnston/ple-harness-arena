from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from ple_arena.suite.tasks import TaskSpec
from ple_arena.testing import FakeMcpServer, McpTool


def bind_mcp(spec: TaskSpec) -> FakeMcpServer | None:
    path = spec.root / "mcp.json"
    if not path.is_file():
        if spec.mcp_servers:
            msg = f"{spec.id} lists MCP servers but has no mcp.json"
            raise ValueError(msg)
        return None
    server = _load(path)
    names = {item.name for item in spec.mcp_servers}
    if server.name not in names:
        msg = f"{path} server {server.name} is not listed on the task"
        raise ValueError(msg)
    return server


def _load(path: Path) -> FakeMcpServer:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        msg = f"{path} is not an object"
        raise ValueError(msg)
    data = cast("dict[str, Any]", raw)
    name = data.get("name")
    if not isinstance(name, str) or not name:
        msg = f"{path} name must be a non-empty string"
        raise ValueError(msg)
    page_size = _page_size(data.get("page_size"), path)
    real = [_tool(item, path) for item in _list(data.get("tools"), path, "tools")]
    filler = data.get("filler", {"count": 0, "chars": 0, "insert_at": 0})
    if not isinstance(filler, dict):
        msg = f"{path} filler must be an object"
        raise ValueError(msg)
    filler_data = cast("dict[str, Any]", filler)
    count = _int(filler_data.get("count", 0), path, "filler.count")
    chars = _int(filler_data.get("chars", 0), path, "filler.chars")
    insert_at = _int(filler_data.get("insert_at", 0), path, "filler.insert_at")
    if count < 0 or chars < 0 or insert_at < 0:
        msg = f"{path} filler counts must be >= 0"
        raise ValueError(msg)
    padding = [_filler_tool(index, chars) for index in range(count)]
    at = min(insert_at, len(padding))
    tools = padding[:at] + real + padding[at:]
    return FakeMcpServer(name, tools, page_size=page_size)


def _filler_tool(index: int, chars: int) -> McpTool:
    sentence = "Unused catalogue entry for a pump tag that this task does not ask for. "
    description = (sentence * (chars // len(sentence) + 1))[:chars]
    return McpTool(
        name=f"unused_{index:03d}",
        description=description,
        input_schema={"type": "object", "properties": {}},
        text="unused",
    )


def _tool(raw: object, path: Path) -> McpTool:
    if not isinstance(raw, dict):
        msg = f"{path} tools must be objects"
        raise ValueError(msg)
    data = cast("dict[str, Any]", raw)
    name = data.get("name")
    description = data.get("description")
    text = data.get("text")
    schema = data.get("input_schema", {"type": "object", "properties": {}})
    if not isinstance(name, str) or not name or not isinstance(description, str) or not isinstance(text, str):
        msg = f"{path} each tool needs name, description and text"
        raise ValueError(msg)
    if not isinstance(schema, dict):
        msg = f"{path} input_schema must be an object"
        raise ValueError(msg)
    arguments = data.get("arguments")
    if arguments is not None and not isinstance(arguments, dict):
        msg = f"{path} arguments must be an object"
        raise ValueError(msg)
    return McpTool(
        name=name,
        description=description,
        input_schema=cast("dict[str, Any]", schema),
        text=text,
        arguments=cast("dict[str, Any] | None", arguments),
    )


def _list(raw: object, path: Path, key: str) -> list[object]:
    if not isinstance(raw, list):
        msg = f"{path} {key} must be a list"
        raise ValueError(msg)
    return cast("list[object]", raw)


def _page_size(raw: object, path: Path) -> int | None:
    if raw is None:
        return None
    size = _int(raw, path, "page_size")
    if size < 1:
        msg = f"{path} page_size must be >= 1"
        raise ValueError(msg)
    return size


def _int(raw: object, path: Path, key: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        msg = f"{path} {key} must be an int"
        raise ValueError(msg)
    return raw
