"""Load an MCP tool catalogue over the task bridge.

The bridge is the only way out to a task MCP server. A failed listing leaves
an empty catalogue and the harness tools still work.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from ple_arena.harnesses.grok_hybrid.catalogue import CatalogueTool
from ple_arena.interface import Bridge, HttpResult, McpServer

_PROTOCOL = "2024-11-05"
_MAX_PAGES = 20
_ACCEPT = "application/json, text/event-stream"


@dataclass(frozen=True)
class CatalogueSnapshot:
    tools: tuple[CatalogueTool, ...]

    def named(self, name: str) -> CatalogueTool | None:
        for tool in self.tools:
            if tool.name == name:
                return tool
        return None


async def load_catalogue(bridge: Bridge, servers: tuple[McpServer, ...]) -> CatalogueSnapshot:
    found: list[CatalogueTool] = []
    for server in servers:
        try:
            found.extend(await _list_server(bridge, server))
        except (ValueError, UnicodeError, json.JSONDecodeError):
            await bridge.log(f"catalogue list failed for {server.name}")
    return CatalogueSnapshot(tuple(found))


async def call_tool(bridge: Bridge, tool: CatalogueTool, arguments: dict[str, Any]) -> str:
    server = McpServer(name=tool.server_name, url=tool.server_url)
    try:
        session = await _initialize(bridge, server)
        result = await _rpc(bridge, server, "tools/call", {"name": tool.name, "arguments": arguments}, session)
    except (ValueError, UnicodeError, json.JSONDecodeError):
        return f"tool call failed for {tool.name}"
    text = _call_text(result)
    return text if text else f"{tool.name} returned no text"


async def _list_server(bridge: Bridge, server: McpServer) -> list[CatalogueTool]:
    session = await _initialize(bridge, server)
    tools: list[CatalogueTool] = []
    cursor: str | None = None
    for _page in range(_MAX_PAGES):
        params: dict[str, Any] = {} if cursor is None else {"cursor": cursor}
        result = await _rpc(bridge, server, "tools/list", params, session)
        raw_tools = result.get("tools")
        if isinstance(raw_tools, list):
            for item in raw_tools:
                parsed = _parse_tool(item, server)
                if parsed is not None:
                    tools.append(parsed)
        next_cursor = result.get("nextCursor")
        if not isinstance(next_cursor, str) or not next_cursor:
            break
        cursor = next_cursor
    return tools


async def _initialize(bridge: Bridge, server: McpServer) -> _Session:
    result, headers = await _rpc_raw(
        bridge,
        server,
        "initialize",
        {
            "protocolVersion": _PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "grok_hybrid", "version": "0"},
        },
        None,
    )
    if not isinstance(result, dict):
        msg = "initialize returned no result"
        raise ValueError(msg)
    version = result.get("protocolVersion")
    protocol = version if isinstance(version, str) and version else _PROTOCOL
    session = _header(headers, "mcp-session-id")
    await _notify(bridge, server, "notifications/initialized", {}, _Session(session, protocol))
    return _Session(session, protocol)


@dataclass(frozen=True)
class _Session:
    session_id: str | None
    protocol: str


async def _rpc(
    bridge: Bridge,
    server: McpServer,
    method: str,
    params: dict[str, Any],
    session: _Session | None,
) -> dict[str, Any]:
    result, _headers = await _rpc_raw(bridge, server, method, params, session)
    if not isinstance(result, dict):
        msg = f"{method} returned no result"
        raise ValueError(msg)
    return result


async def _rpc_raw(
    bridge: Bridge,
    server: McpServer,
    method: str,
    params: dict[str, Any],
    session: _Session | None,
) -> tuple[Any, dict[str, str]]:
    body = json.dumps({"jsonrpc": "2.0", "id": method, "method": method, "params": params}).encode()
    result = await bridge.http("POST", server.url, headers=_headers(session), body=body, timeout_sec=60)
    return _decode(result, method)


async def _notify(bridge: Bridge, server: McpServer, method: str, params: dict[str, Any], session: _Session) -> None:
    body = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}).encode()
    await bridge.http("POST", server.url, headers=_headers(session), body=body, timeout_sec=60)


def _headers(session: _Session | None) -> dict[str, str]:
    headers = {"Accept": _ACCEPT, "Content-Type": "application/json"}
    if session is None:
        return headers
    headers["MCP-Protocol-Version"] = session.protocol
    if session.session_id:
        headers["Mcp-Session-Id"] = session.session_id
    return headers


def _decode(result: HttpResult, method: str) -> tuple[Any, dict[str, str]]:
    if not result.ok:
        msg = result.error or f"{method} failed"
        raise ValueError(msg)
    if not result.body:
        return {}, result.headers
    payload = json.loads(result.body.decode("utf-8"))
    if not isinstance(payload, dict):
        msg = f"{method} response was not an object"
        raise ValueError(msg)
    if "error" in payload:
        msg = f"{method} error"
        raise ValueError(msg)
    return payload.get("result"), result.headers


def _parse_tool(item: object, server: McpServer) -> CatalogueTool | None:
    if not isinstance(item, dict):
        return None
    name = item.get("name")
    description = item.get("description", "")
    parameters = item.get("inputSchema", {"type": "object", "properties": {}})
    if not isinstance(name, str) or not name or not isinstance(description, str) or not isinstance(parameters, dict):
        return None
    return CatalogueTool(name, description, parameters, server.name, server.url)


def _call_text(result: dict[str, Any]) -> str:
    content = result.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(parts)


def _header(headers: dict[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None
