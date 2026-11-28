from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from ple_arena.harnesses.ledger_adaptive.policy import UNUSED_TOOL_TURNS
from ple_arena.interface import Bridge, McpServer

CORE_TOOLS = ("batch", "exec", "read_file", "write_file")

_CORE_SCHEMAS: dict[str, tuple[str, dict[str, Any]]] = {
    "batch": (
        "Run up to 8 exec, read_file, write_file, or MCP calls in order.",
        {
            "type": "object",
            "properties": {
                "calls": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"name": {"type": "string"}, "arguments": {"type": "object"}},
                        "required": ["name"],
                    },
                }
            },
            "required": ["calls"],
        },
    ),
    "exec": (
        "Run a shell command in the task workdir.",
        {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
    ),
    "read_file": (
        "Read a file from the task workdir.",
        {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    ),
    "write_file": (
        "Write a file in the task workdir. Pass content or content_b64.",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "content_b64": {"type": "string"},
            },
            "required": ["path"],
        },
    ),
}


@dataclass(frozen=True)
class McpTool:
    name: str
    remote_name: str
    description: str
    parameters: dict[str, Any]
    url: str
    headers: dict[str, str]


@dataclass(frozen=True)
class _Rpc:
    headers: dict[str, str]
    payload: dict[str, Any] | None


_SCHEMA_CAP = 4096
_CATALOGUE_CAP = 64 * 1024


def offered_names(mcp_names: list[str], last_used: dict[str, int], turn: int) -> list[str]:
    names = list(CORE_TOOLS)
    refresh = turn > 0 and turn % (UNUSED_TOOL_TURNS + 2) == 0
    eligible: list[tuple[int, str]] = []
    for name in mcp_names:
        used = last_used.get(name)
        recent = used is not None and used >= turn - UNUSED_TOOL_TURNS
        if turn < UNUSED_TOOL_TURNS or recent or refresh:
            eligible.append((used if used is not None else -1, name))
    eligible.sort(key=lambda item: item[0], reverse=True)
    names.extend(name for _used, name in eligible)
    return names


def tool_json_size(tools: list[dict[str, Any]]) -> int:
    encoded = json.dumps(tools, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return len(encoded)


def openai_tools(names: list[str], mcp: dict[str, McpTool]) -> list[dict[str, Any]]:
    core: list[dict[str, Any]] = []
    extras: list[dict[str, Any]] = []
    for name in names:
        if name in _CORE_SCHEMAS:
            description, parameters = _CORE_SCHEMAS[name]
            core.append(_function_tool(name, description, parameters))
        elif name in mcp:
            extras.append(_function_tool(name, _fit_text(mcp[name].description), _fit_schema(mcp[name].parameters)))
    selected = list(core)
    for tool in extras:
        if tool_json_size([*selected, tool]) > _CATALOGUE_CAP:
            continue
        selected.append(tool)
    return selected


def _fit_text(text: str) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= _SCHEMA_CAP:
        return text
    return raw[:_SCHEMA_CAP].decode("utf-8", errors="ignore")


def _fit_schema(parameters: dict[str, Any]) -> dict[str, Any]:
    raw = json.dumps(parameters, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(raw) <= _SCHEMA_CAP:
        return parameters
    return {"type": "object"}


def parse_mcp_body(body: bytes) -> dict[str, Any] | None:
    text = body.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    try:
        if text.startswith("{"):
            parsed = json.loads(text)
            return parsed if isinstance(parsed, dict) else None
        for line in reversed(text.splitlines()):
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload and payload != "[DONE]":
                parsed = json.loads(payload)
                return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None
    return None


async def load_mcp_tools(bridge: Bridge, servers: tuple[McpServer, ...]) -> dict[str, McpTool]:
    found: dict[str, McpTool] = {}
    for server in servers:
        for tool in await _list_server(bridge, server.url):
            name = tool.name
            if name in _CORE_SCHEMAS or name in found:
                name = f"mcp_{tool.remote_name}"
            if name in _CORE_SCHEMAS or name in found:
                continue
            found[name] = McpTool(name, tool.remote_name, tool.description, tool.parameters, tool.url, tool.headers)
    return found


async def _list_server(bridge: Bridge, url: str) -> list[McpTool]:
    init_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "ledger_adaptive", "version": "0.1"},
        },
    }
    init = await _post(bridge, url, init_body, {})
    if init is None:
        return []
    headers = _session_headers(init.headers, init.payload)
    await _post(bridge, url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, headers)
    listed = await _post(bridge, url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers)
    if listed is None or listed.payload is None:
        return []
    result = listed.payload.get("result")
    if not isinstance(result, dict):
        return []
    raw_tools = result.get("tools")
    if not isinstance(raw_tools, list):
        return []
    tools: list[McpTool] = []
    for item in raw_tools:
        tool = _mcp_tool(item, url, headers)
        if tool is not None:
            tools.append(tool)
    return tools


def _mcp_tool(item: Any, url: str, headers: dict[str, str]) -> McpTool | None:
    if not isinstance(item, dict):
        return None
    name = item.get("name")
    if not isinstance(name, str) or not name:
        return None
    description = item.get("description")
    if not isinstance(description, str):
        description = "MCP tool"
    schema = item.get("inputSchema")
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}}
    return McpTool(name, name, description, schema, url, dict(headers))


def _session_headers(headers: dict[str, str], payload: dict[str, Any] | None) -> dict[str, str]:
    lowered = {key.lower(): value for key, value in headers.items()}
    out: dict[str, str] = {}
    session = lowered.get("mcp-session-id")
    if session:
        out["Mcp-Session-Id"] = session
    version = lowered.get("mcp-protocol-version")
    if version is None and isinstance(payload, dict):
        result = payload.get("result")
        if isinstance(result, dict) and isinstance(result.get("protocolVersion"), str):
            version = result["protocolVersion"]
    if version:
        out["MCP-Protocol-Version"] = version
    return out


async def _post(bridge: Bridge, url: str, payload: dict[str, Any], headers: dict[str, str]) -> _Rpc | None:
    merged = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", **headers}
    try:
        result = await bridge.http("POST", url, merged, json.dumps(payload).encode())
    except (TypeError, ValueError):
        return None
    if not result.ok:
        return None
    return _Rpc(result.headers, parse_mcp_body(result.body))


def _function_tool(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}
