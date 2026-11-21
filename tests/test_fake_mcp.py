from __future__ import annotations

import asyncio
import json
import re
import tempfile
from pathlib import Path
from typing import Any

from ple_arena.interface import McpServer, TaskMessage
from ple_arena.testing import FakeMcpServer, LocalBridge, McpTool

_ACCEPT = "application/json, text/event-stream"
_TOOL = McpTool(
    name="boring_log",
    description="Soil layers for one borehole.",
    input_schema={"type": "object", "properties": {"hole_id": {"type": "string"}}, "required": ["hole_id"]},
    text="hole_id,soil,thickness_m,n\nBH-4,CL,2.4,12\n",
    arguments={"hole_id": "BH-4"},
)


def _messages(body: str) -> list[dict[str, Any]]:
    text = body.strip()
    if text.startswith(("{", "[")):
        chunks = [text]
    else:
        chunks = [
            "\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
            for block in re.split(r"\r?\n\r?\n", text)
        ]
    found: list[dict[str, Any]] = []
    for chunk in filter(None, chunks):
        try:
            data = json.loads(chunk)
        except ValueError:
            continue
        rows = data if isinstance(data, list) else [data]
        found.extend(item for item in rows if isinstance(item, dict))
    return found


def _bridge(server: FakeMcpServer) -> LocalBridge:
    task = TaskMessage(
        instruction="call the server",
        mcp_servers=(McpServer(name=server.name, url="http://127.0.0.1:8000/mcp/"),),
    )
    return LocalBridge(Path(tempfile.mkdtemp()), task, mcp=server)


class _Client:
    def __init__(self, bridge: LocalBridge, *, accept: str = _ACCEPT) -> None:
        self.bridge = bridge
        self.headers = {"Content-Type": "application/json", "Accept": accept}
        self._ids = 0

    async def rpc(
        self, method: str, params: dict[str, Any] | None = None, *, notify: bool = False
    ) -> dict[str, Any] | None:
        self._ids += 1
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if not notify:
            message["id"] = self._ids
        reply = await self.bridge.http(
            "POST", "http://127.0.0.1:8000/mcp/", dict(self.headers), json.dumps(message).encode()
        )
        assert reply.ok
        for key, value in reply.headers.items():
            if key.lower() == "mcp-session-id":
                self.headers["Mcp-Session-Id"] = value
        if notify:
            return None
        assert reply.status < 400, reply.body
        body = reply.body.decode()
        for answer in _messages(body):
            if answer.get("id") == message["id"]:
                assert "error" not in answer
                result = answer.get("result")
                assert isinstance(result, dict)
                return result
        raise AssertionError(body)

    async def handshake(self) -> None:
        result = await self.rpc(
            "initialize",
            {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "harness", "version": "1.0"}},
        )
        assert result is not None
        version = result.get("protocolVersion")
        assert version == "2025-06-18"
        self.headers["MCP-Protocol-Version"] = version
        await self.rpc("notifications/initialized", notify=True)


def test_kit_client_can_list_and_call() -> None:
    bridge = _bridge(FakeMcpServer("ground", [_TOOL]))
    client = _Client(bridge)

    async def run() -> dict[str, Any]:
        await client.handshake()
        listed = await client.rpc("tools/list", {})
        assert listed is not None
        names = [item["name"] for item in listed["tools"]]
        assert names == ["boring_log"]
        called = await client.rpc("tools/call", {"name": "boring_log", "arguments": {"hole_id": "BH-4"}})
        assert called is not None
        return called

    called = asyncio.run(run())
    assert called["isError"] is False
    assert "BH-4,CL,2.4,12" in called["content"][0]["text"]


def test_sse_body_parses_when_event_stream_is_first() -> None:
    bridge = _bridge(FakeMcpServer("ground", [_TOOL]))
    client = _Client(bridge, accept="text/event-stream, application/json")

    async def run() -> dict[str, Any]:
        await client.handshake()
        listed = await client.rpc("tools/list", {})
        assert listed is not None
        return listed

    listed = asyncio.run(run())
    assert listed["tools"][0]["name"] == "boring_log"


def test_tools_list_pages_with_next_cursor() -> None:
    tools = [
        McpTool(name=f"t{index}", description="d", input_schema={"type": "object"}, text=str(index))
        for index in range(3)
    ]
    bridge = _bridge(FakeMcpServer("ground", tools, page_size=2))
    client = _Client(bridge)

    async def run() -> list[str]:
        await client.handshake()
        first = await client.rpc("tools/list", {})
        assert first is not None
        assert first["nextCursor"] == "2"
        second = await client.rpc("tools/list", {"cursor": first["nextCursor"]})
        assert second is not None
        assert "nextCursor" not in second
        return [item["name"] for item in first["tools"] + second["tools"]]

    assert asyncio.run(run()) == ["t0", "t1", "t2"]


def test_missing_session_is_rejected() -> None:
    bridge = _bridge(FakeMcpServer("ground", [_TOOL]))

    async def run() -> int:
        reply = await bridge.http(
            "POST",
            "http://127.0.0.1:8000/mcp/",
            {"Content-Type": "application/json", "Accept": _ACCEPT},
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}).encode(),
        )
        return reply.status

    assert asyncio.run(run()) == 404


def test_accept_must_list_both_types() -> None:
    bridge = _bridge(FakeMcpServer("ground", [_TOOL]))

    async def run() -> int:
        reply = await bridge.http(
            "POST",
            "http://127.0.0.1:8000/mcp/",
            {"Accept": "application/json"},
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode(),
        )
        return reply.status

    assert asyncio.run(run()) == 406


def test_get_is_not_the_json_rpc_channel() -> None:
    bridge = _bridge(FakeMcpServer("ground", [_TOOL]))
    reply = asyncio.run(bridge.http("GET", "http://127.0.0.1:8000/mcp/", {"Accept": _ACCEPT}, b""))
    assert reply.status == 405


def test_url_outside_the_task_server_is_refused(tmp_path: Path) -> None:
    task = TaskMessage(
        instruction="",
        mcp_servers=(McpServer(name="ground", url="http://127.0.0.1:8000/mcp/"),),
    )
    bridge = LocalBridge(tmp_path, task, mcp=FakeMcpServer("ground", [_TOOL]))
    refused = asyncio.run(bridge.http("POST", "http://127.0.0.1:8000/mcp/../secret", {"Accept": _ACCEPT}, b"{}"))
    assert refused.ok is False
    other = asyncio.run(bridge.http("POST", "http://127.0.0.1:9/mcp/", {"Accept": _ACCEPT}, b"{}"))
    assert other.ok is False


def test_bridge_without_a_server_still_refuses(tmp_path: Any) -> None:
    bridge = LocalBridge(tmp_path, TaskMessage(instruction=""))
    reply = asyncio.run(bridge.http("POST", "http://127.0.0.1:8000/mcp/", None, b"{}"))
    assert reply.ok is False
