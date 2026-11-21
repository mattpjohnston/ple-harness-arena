"""Small offline doubles so harness tests need no model, network or container.

LocalBridge runs commands in a scratch directory with subprocess. It is a test
double, not a sandbox: never point it at a real task's graders or at files
outside the scratch directory. The stress suite's runner (docs/interface.md)
builds on these.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ple_arena.interface import ExecResult, HttpResult, McpServer, ModelReply, TaskMessage


class LocalBridge:
    def __init__(self, workdir: Path, task: TaskMessage, mcp: FakeMcpServer | None = None) -> None:
        self.workdir = workdir.resolve()
        self.task = task
        self.mcp = mcp
        self.logs: list[str] = []
        self.usage_records: list[tuple[str | None, int, int, int]] = []

    def _path(self, path: str) -> Path:
        p = Path(path)
        if p.is_absolute():
            # Map the task's workdir (for example /app) onto the scratch directory.
            p = p.relative_to(self.task.workdir) if p.is_relative_to(self.task.workdir) else Path(*p.parts[1:])
        resolved = (self.workdir / p).resolve()
        if not resolved.is_relative_to(self.workdir):
            msg = f"path escapes the scratch directory: {path}"
            raise PermissionError(msg)
        return resolved

    async def exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        limits = self.task.limits
        timeout = min(timeout_sec or 120, limits.exec_timeout_sec)
        proc = await asyncio.create_subprocess_exec(
            "bash",
            "-c",
            command,
            cwd=self.workdir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return ExecResult(exit_code=124, output="", timed_out=True)
        text = out.decode("utf-8", errors="replace")
        cap = limits.max_output_bytes
        truncated = len(text.encode()) > cap
        if truncated:
            half = cap // 2
            text = text[:half] + "\n...\n" + text[-half:]
        return ExecResult(exit_code=proc.returncode or 0, output=text, truncated=truncated)

    async def read_file(self, path: str) -> bytes | None:
        try:
            p = self._path(path)
        except PermissionError:
            return None
        return p.read_bytes() if p.is_file() else None

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        if len(content) > self.task.limits.max_write_bytes:
            return False
        try:
            p = self._path(path)
        except PermissionError:
            return False
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("ab" if append else "wb") as f:
            f.write(content)
        return True

    async def http(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout_sec: int | None = None,
    ) -> HttpResult:
        del timeout_sec
        if self.mcp is None or not mcp_url_allowed(url, self.task.mcp_servers):
            return HttpResult(ok=False, error=f"no MCP server at {url} in local runs")
        return self.mcp.handle(method, url, headers or {}, body or b"")

    async def log(self, text: str) -> None:
        self.logs.append(text)

    async def usage(self, model: str | None, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0) -> None:
        self.usage_records.append((model, input_tokens, output_tokens, cache_read_tokens))


@dataclass
class ScriptedModel:
    """Replays fixed replies in order. A callable reply sees the messages so far."""

    replies: Sequence[ModelReply | Callable[[list[dict[str, Any]]], ModelReply]]
    calls: list[list[dict[str, Any]]] = field(default_factory=list)

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> ModelReply:
        del tools, options
        if len(self.calls) >= len(self.replies):
            msg = "ScriptedModel ran out of replies"
            raise RuntimeError(msg)
        reply = self.replies[len(self.calls)]
        self.calls.append(list(messages))
        return reply if isinstance(reply, ModelReply) else reply(messages)


class FakeClock:
    """Time moves only when the harness sleeps or a test calls advance()."""

    def __init__(self, budget_sec: float | None = 21600) -> None:
        self._now = 0.0
        self._budget = budget_sec

    def elapsed(self) -> float:
        return self._now

    def remaining(self) -> float | None:
        return None if self._budget is None else max(0.0, self._budget - self._now)

    async def sleep(self, seconds: float) -> None:
        self._now += max(0.0, seconds)

    def advance(self, seconds: float) -> None:
        self._now += seconds


class WallClock:
    def __init__(self, budget_sec: float | None) -> None:
        self._start = time.monotonic()
        self._budget = budget_sec

    def elapsed(self) -> float:
        return time.monotonic() - self._start

    def remaining(self) -> float | None:
        return None if self._budget is None else max(0.0, self._budget - self.elapsed())

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


_MCP_VERSIONS = frozenset({"2025-03-26", "2025-06-18"})
_MCP_DEFAULT_VERSION = "2025-06-18"


@dataclass(frozen=True)
class McpTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    text: str
    arguments: dict[str, Any] | None = None


class FakeMcpServer:
    """Reply shape for the kit client in `sample_submissions/taskbridge.py`.

    A JSON object or one SSE `data:` message, `Mcp-Session-Id` after initialize,
    and `MCP-Protocol-Version` on later calls.
    """

    def __init__(self, name: str, tools: Sequence[McpTool], *, page_size: int | None = None) -> None:
        self.name = name
        self.tools = tuple(tools)
        self.page_size = page_size
        self._sessions: dict[str, str] = {}

    def handle(self, method: str, url: str, headers: Mapping[str, str], body: bytes) -> HttpResult:
        del url
        opened = _open_rpc(method, headers, body)
        if isinstance(opened, HttpResult):
            return opened
        message, params, sse = opened
        return self._dispatch(message, params, headers, sse=sse)

    def _dispatch(
        self,
        message: Mapping[str, Any],
        params: Mapping[str, Any],
        headers: Mapping[str, str],
        *,
        sse: bool,
    ) -> HttpResult:
        rpc_method = message.get("method")
        rpc_id = message.get("id")
        if rpc_method == "initialize":
            return self._initialize(rpc_id, params, sse=sse)
        if isinstance(rpc_method, str) and rpc_method.startswith("notifications/"):
            return self._notify(headers)
        if self._session(headers) is None:
            return _http_json(
                404, {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32001, "message": "session not found"}}
            )
        if rpc_method == "tools/list":
            return self._list_tools(rpc_id, params, sse=sse)
        if rpc_method == "tools/call":
            return self._call_tool(rpc_id, params, sse=sse)
        return _rpc_error(rpc_id, -32601, "method not found", sse=sse)

    def _initialize(self, rpc_id: object, params: Mapping[str, Any], *, sse: bool) -> HttpResult:
        requested = params.get("protocolVersion")
        version = requested if isinstance(requested, str) and requested in _MCP_VERSIONS else _MCP_DEFAULT_VERSION
        session = uuid.uuid4().hex
        self._sessions[session] = version
        result = {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": self.name, "version": "1.0"},
        }
        return _rpc_result(
            rpc_id,
            result,
            sse=sse,
            extra={"Mcp-Session-Id": session, "MCP-Protocol-Version": version},
        )

    def _notify(self, headers: Mapping[str, str]) -> HttpResult:
        if self._session(headers) is None:
            return _http_json(
                404,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "session not found"}},
            )
        return HttpResult(ok=True, status=202, headers={"Content-Type": "application/json"}, body=b"")

    def _list_tools(self, rpc_id: object, params: Mapping[str, Any], *, sse: bool) -> HttpResult:
        start, error = _cursor(params.get("cursor"), len(self.tools))
        if error is not None:
            return _rpc_error(rpc_id, -32602, error, sse=sse)
        end = len(self.tools) if self.page_size is None else min(len(self.tools), start + self.page_size)
        tools = [
            {"name": tool.name, "description": tool.description, "inputSchema": tool.input_schema}
            for tool in self.tools[start:end]
        ]
        result: dict[str, Any] = {"tools": tools}
        if end < len(self.tools):
            result["nextCursor"] = str(end)
        return _rpc_result(rpc_id, result, sse=sse)

    def _call_tool(self, rpc_id: object, params: Mapping[str, Any], *, sse: bool) -> HttpResult:
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return _rpc_error(rpc_id, -32602, "invalid params", sse=sse)
        tool = next((item for item in self.tools if item.name == name), None)
        if tool is None:
            return _rpc_result(rpc_id, _tool_result("unknown tool", error=True), sse=sse)
        if tool.arguments is not None and arguments != tool.arguments:
            return _rpc_result(rpc_id, _tool_result("arguments do not match", error=True), sse=sse)
        return _rpc_result(rpc_id, _tool_result(tool.text, error=False), sse=sse)

    def _session(self, headers: Mapping[str, str]) -> str | None:
        session = _header(headers, "mcp-session-id")
        version = _header(headers, "mcp-protocol-version")
        if session is None or version is None:
            return None
        if self._sessions.get(session) != version:
            return None
        return session


def mcp_url_allowed(url: str, servers: Sequence[McpServer]) -> bool:
    if "\\" in url or "%2f" in url.lower() or "%5c" in url.lower():
        return False
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or parsed.hostname is None:
        return False
    path = parsed.path or "/"
    if ";" in path or "%3b" in path.lower():
        return False
    segments = [segment for segment in path.split("/") if segment]
    if any(segment in {".", ".."} for segment in segments):
        return False
    for server in servers:
        base = urlsplit(server.url)
        if (parsed.scheme, parsed.hostname, parsed.port) != (base.scheme, base.hostname, base.port):
            continue
        base_path = base.path.rstrip("/") or ""
        target = path.rstrip("/") or ""
        if target == base_path or target.startswith(base_path + "/"):
            return True
    return False


def _open_rpc(
    method: str, headers: Mapping[str, str], body: bytes
) -> HttpResult | tuple[dict[str, Any], dict[str, Any], bool]:
    shaped = _http_shape(method, headers)
    if shaped is not None and not isinstance(shaped, list):
        return shaped
    media = shaped or []
    parsed = _parse_rpc(body)
    if isinstance(parsed, HttpResult):
        return parsed
    return parsed[0], parsed[1], bool(media) and media[0] == "text/event-stream"


def _http_shape(method: str, headers: Mapping[str, str]) -> HttpResult | list[str] | None:
    if method.upper() != "POST":
        return HttpResult(ok=True, status=405, headers={"Allow": "POST"}, body=b"")
    media = _media_types(_header(headers, "accept") or "")
    if "application/json" not in media or "text/event-stream" not in media:
        return _http_json(406, {"error": "Accept must list application/json and text/event-stream"})
    return media


def _parse_rpc(body: bytes) -> HttpResult | tuple[dict[str, Any], dict[str, Any]]:
    try:
        message = json.loads(body.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return _http_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
    if not isinstance(message, dict):
        return _rpc_error(None, -32600, "invalid request")
    rpc_method = message.get("method")
    if not isinstance(rpc_method, str) or not rpc_method:
        return _rpc_error(message.get("id"), -32600, "invalid request")
    params = message.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return _rpc_error(message.get("id"), -32602, "invalid params")
    return message, params


def _header(headers: Mapping[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


def _media_types(accept: str) -> list[str]:
    return [part.split(";", 1)[0].strip().lower() for part in accept.split(",") if part.strip()]


def _cursor(raw: object, count: int) -> tuple[int, str | None]:
    if raw is None or raw == "":
        return 0, None
    if not isinstance(raw, str) or not raw.isdigit():
        return 0, "invalid cursor"
    start = int(raw)
    if start < 0 or start > count:
        return 0, "invalid cursor"
    return start, None


def _tool_result(text: str, *, error: bool) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def _rpc_result(
    rpc_id: object,
    result: dict[str, Any],
    *,
    sse: bool,
    extra: dict[str, str] | None = None,
) -> HttpResult:
    return _encode(200, {"jsonrpc": "2.0", "id": rpc_id, "result": result}, sse=sse, extra=extra)


def _rpc_error(rpc_id: object, code: int, message: str, *, sse: bool = False) -> HttpResult:
    payload = {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}
    return _encode(200, payload, sse=sse, extra=None)


def _http_json(status: int, payload: dict[str, Any]) -> HttpResult:
    return _encode(status, payload, sse=False, extra=None)


def _encode(status: int, payload: dict[str, Any], *, sse: bool, extra: dict[str, str] | None) -> HttpResult:
    encoded = json.dumps(payload).encode()
    if sse:
        body = b"event: message\ndata: " + encoded + b"\n\n"
        content_type = "text/event-stream"
    else:
        body = encoded
        content_type = "application/json"
    headers = {"Content-Type": content_type}
    if extra:
        headers.update(extra)
    return HttpResult(ok=True, status=status, headers=headers, body=body)
