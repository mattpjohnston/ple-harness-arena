"""In-process MCP catalogue for a synthetic task.

`mcp.json` names the real tools. `filler` adds unread catalogue entries so a
harness can be shown a few hundred kilobytes of tool definitions. The bytes
are built when the task runs. They are not stored in git.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from ple_arena.interface import HttpResult
from ple_arena.suite.tasks import TaskSpec

_FILLER = "Spare pump index entry. "


@dataclass(frozen=True)
class SuiteMcp:
    name: str
    url: str
    tools: tuple[dict[str, Any], ...]
    results: dict[str, str]

    def matches(self, url: str) -> bool:
        return url == self.url or url.startswith(self.url)

    def handle(self, body: bytes | None) -> HttpResult:
        payload = _payload(body)
        if isinstance(payload, HttpResult):
            return payload
        return self._method(payload)

    def _method(self, payload: dict[str, Any]) -> HttpResult:
        method = payload.get("method")
        if method == "notifications/initialized":
            return HttpResult(ok=True, status=202, body=b"")
        built = {
            "initialize": self._initialize,
            "tools/list": self._list_tools,
            "tools/call": self._call_tool,
        }.get(method if isinstance(method, str) else "")
        if built is None:
            return HttpResult(ok=False, error=f"unknown MCP method {method}")
        result, headers = built(payload)
        return _ok(payload, result, headers)

    def catalogue_bytes(self) -> int:
        return len(json.dumps(list(self.tools)).encode())

    def _initialize(self, _payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
        result = {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": self.name, "version": "0"},
        }
        return result, {"Mcp-Session-Id": "suite"}

    def _list_tools(self, _payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
        return {"tools": list(self.tools)}, {}

    def _call_tool(self, payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
        params = payload.get("params")
        name = params.get("name") if isinstance(params, dict) else None
        text = self.results.get(name, "") if isinstance(name, str) else ""
        return {"content": [{"type": "text", "text": text}]}, {}


def load_mcp(spec: TaskSpec) -> SuiteMcp | None:
    path = spec.root / "mcp.json"
    if not path.is_file():
        if spec.mcp_servers:
            msg = f"{spec.id} lists MCP servers but has no mcp.json"
            raise ValueError(msg)
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        msg = f"{path} is not an object"
        raise ValueError(msg)
    name = raw.get("name")
    if not isinstance(name, str) or not name:
        msg = f"{path} name must be a string"
        raise ValueError(msg)
    servers = [server for server in spec.mcp_servers if server.name == name]
    if not servers:
        msg = f"{path} server {name} is not listed on the task"
        raise ValueError(msg)
    listed = raw.get("tools")
    if not isinstance(listed, list):
        msg = f"{path} tools must be a list"
        raise ValueError(msg)
    filler = raw.get("filler", {"count": 0, "chars": 0})
    if not isinstance(filler, dict):
        msg = f"{path} filler must be an object"
        raise ValueError(msg)
    count = _int(filler.get("count", 0), path, "filler.count")
    chars = _int(filler.get("chars", 0), path, "filler.chars")
    tools: list[dict[str, Any]] = []
    results: dict[str, str] = {}
    for index in range(count):
        tools.append(_filler_tool(index, chars))
    for item in listed:
        tool, text = _real_tool(item, path)
        tools.append(tool)
        results[tool["name"]] = text
    return SuiteMcp(name, servers[0].url, tuple(tools), results)


def _filler_tool(index: int, chars: int) -> dict[str, Any]:
    description = (_FILLER * (chars // len(_FILLER) + 1))[:chars]
    return {
        "name": f"unused_{index:03d}",
        "description": description,
        "inputSchema": {"type": "object", "properties": {}},
    }


def _real_tool(item: object, path: object) -> tuple[dict[str, Any], str]:
    if not isinstance(item, dict):
        msg = f"{path} tools must be objects"
        raise ValueError(msg)
    name = item.get("name")
    description = item.get("description")
    text = item.get("text", "")
    schema = item.get("input_schema", {"type": "object", "properties": {}})
    if not isinstance(name, str) or not name or not isinstance(description, str) or not isinstance(text, str):
        msg = f"{path} each tool needs name, description and text"
        raise ValueError(msg)
    if not isinstance(schema, dict):
        msg = f"{path} input_schema must be an object"
        raise ValueError(msg)
    return {"name": name, "description": description, "inputSchema": schema}, text


def _payload(body: bytes | None) -> dict[str, Any] | HttpResult:
    try:
        payload = json.loads(body or b"{}")
    except (UnicodeError, json.JSONDecodeError):
        return HttpResult(ok=False, error="malformed MCP body")
    if not isinstance(payload, dict):
        return HttpResult(ok=False, error="malformed MCP body")
    return payload


def _ok(payload: dict[str, Any], result: dict[str, Any], headers: dict[str, str] | None = None) -> HttpResult:
    body = {"jsonrpc": "2.0", "id": payload.get("id"), "result": result}
    return HttpResult(ok=True, status=200, headers=headers or {}, body=json.dumps(body).encode())


def _int(raw: object, path: object, key: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        msg = f"{path} {key} must be an int >= 0"
        raise ValueError(msg)
    return raw
