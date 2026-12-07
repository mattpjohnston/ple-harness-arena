from __future__ import annotations

import base64
import binascii
import json
import shlex
from dataclasses import dataclass
from typing import Any

from ple_arena.harnesses.ledger_adaptive.catalogue import McpTool
from ple_arena.harnesses.ledger_adaptive.policy import BATCH_LIMIT, TOOL_RESULT_CHAR_CAP
from ple_arena.interface import Bridge, ModelReply


@dataclass
class _Ctx:
    bridge: Bridge
    mcp: dict[str, McpTool]
    last_used: dict[str, int]
    turn: int
    workdir: str
    nested: bool = False


async def run_tool_calls(
    reply: ModelReply,
    bridge: Bridge,
    mcp: dict[str, McpTool],
    last_used: dict[str, int],
    turn: int,
    *,
    workdir: str,
) -> list[dict[str, Any]]:
    assistant: dict[str, Any] = {"role": "assistant", "content": reply.content or ""}
    if reply.tool_calls:
        assistant["tool_calls"] = [
            {"id": call.id, "type": "function", "function": {"name": call.name, "arguments": call.arguments}}
            for call in reply.tool_calls
        ]
    messages = [assistant]
    for call in reply.tool_calls:
        last_used[call.name] = turn
        ctx = _Ctx(bridge, mcp, last_used, turn, workdir)
        text = await _from_json(call.name, call.arguments, ctx)
        messages.append({"role": "tool", "tool_call_id": call.id, "content": text[:TOOL_RESULT_CHAR_CAP]})
    return messages


async def _from_json(name: str, raw: str, ctx: _Ctx) -> str:
    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return "invalid arguments"
    if not isinstance(parsed, dict):
        return "invalid arguments"
    return await _invoke(name, parsed, ctx)


async def _invoke(name: str, args: dict[str, Any], ctx: _Ctx) -> str:
    if name == "batch" and ctx.nested:
        text = "nested batch is not supported"
    elif name == "batch":
        text = await _batch(args, ctx)
    elif name == "exec":
        text = await _exec(args, ctx.bridge)
    elif name == "read_file":
        text = await _read(args, ctx.bridge, ctx.workdir)
    elif name == "write_file":
        text = await _write(args, ctx.bridge, ctx.workdir)
    elif name not in ctx.mcp:
        text = f"unknown tool {name}"
    else:
        text = await _mcp(ctx.mcp[name], args, ctx.bridge)
    return text


async def _batch(args: dict[str, Any], ctx: _Ctx) -> str:
    calls = args.get("calls")
    if not isinstance(calls, list):
        return "invalid batch"
    lines: list[str] = []
    seen_reads: set[str] = set()
    for index, call in enumerate(calls):
        if index >= BATCH_LIMIT:
            lines.append("error: batch limit")
            break
        lines.append(await _batch_call(call, ctx, seen_reads))
    return "\n".join(lines)


async def _batch_call(call: Any, ctx: _Ctx, seen_reads: set[str]) -> str:
    if not isinstance(call, dict):
        return "invalid call"
    name = call.get("name")
    if not isinstance(name, str):
        return "invalid call"
    parsed = _batch_args(call.get("arguments", {}))
    if parsed is None:
        return f"{name}: invalid arguments"
    path = parsed.get("path")
    if name == "read_file" and isinstance(path, str) and path in seen_reads:
        return f"(same read of {path})"
    if name == "read_file" and isinstance(path, str):
        seen_reads.add(path)
    ctx.last_used[name] = ctx.turn
    nested = _Ctx(ctx.bridge, ctx.mcp, ctx.last_used, ctx.turn, ctx.workdir, nested=True)
    return await _invoke(name, parsed, nested)


def _batch_args(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return None
    else:
        parsed = raw
    if not isinstance(parsed, dict):
        return None
    return parsed


async def _exec(args: dict[str, Any], bridge: Bridge) -> str:
    command = args.get("command")
    if not isinstance(command, str) or not command or "\x00" in command:
        return "exec: missing command"
    try:
        result = await bridge.exec(command)
    except Exception:
        return "exec: failed"
    timed_out = "true" if result.timed_out else "false"
    return f"exit_code={result.exit_code}\ntimed_out={timed_out}\n{result.output}"


async def _read(args: dict[str, Any], bridge: Bridge, workdir: str) -> str:
    path = _within(args.get("path"), workdir)
    if path is None or not await _resolves_inside(bridge, workdir, path):
        return "read_file: missing path"
    try:
        data = await bridge.read_file(path)
    except Exception:
        return f"read_file: missing {path}"
    if data is None:
        return f"read_file: missing {path}"
    return data.decode("utf-8", errors="replace")


async def _resolves_inside(bridge: Bridge, workdir: str, path: str) -> bool:
    root = workdir.replace("\\", "/").rstrip("/")
    if not path.startswith(f"{root}/"):
        return False
    relative = path[len(root) + 1 :]
    code = (
        "import os,sys\n"
        "root=os.path.realpath('.')\n"
        "target=os.path.realpath(sys.argv[1])\n"
        "inside=target==root or target.startswith(root+os.sep)\n"
        "print('INSIDE' if inside else 'OUTSIDE')\n"
    )
    command = f"python3 -c {shlex.quote(code)} {shlex.quote(relative)}"
    try:
        result = await bridge.exec(command)
    except Exception:
        return False
    return result.exit_code == 0 and result.output.strip() == "INSIDE"


async def _write(args: dict[str, Any], bridge: Bridge, workdir: str) -> str:
    path = _confined(args.get("path"), workdir)
    if path is None:
        return "write_file: missing path"
    payload = _file_bytes(args)
    if payload is None:
        return "write_file: missing content"
    try:
        ok = await bridge.write_file(path, payload)
    except Exception:
        return "write_file: rejected"
    return "write_file: ok" if ok else "write_file: rejected"


def _within(path: Any, workdir: str) -> str | None:
    safe = _safe_path(path)
    if safe is None:
        return None
    root = workdir.replace("\\", "/").rstrip("/")
    parts = [part for part in safe.replace("\\", "/").split("/") if part]
    if not root.startswith("/") or ".." in root.split("/") or ".." in parts or "." in parts:
        return None
    normalized = "/" + "/".join(parts)
    if not normalized.startswith(f"{root}/"):
        return None
    return normalized


def _confined(path: Any, workdir: str) -> str | None:
    normalized = _within(path, workdir)
    if normalized is None or "/.ledger_adaptive/" in f"{normalized}/":
        return None
    return normalized


def _safe_path(path: Any) -> str | None:
    if not isinstance(path, str) or not path or "\x00" in path:
        return None
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return path


def _file_bytes(args: dict[str, Any]) -> bytes | None:
    encoded = args.get("content_b64")
    if encoded is not None:
        if not isinstance(encoded, str):
            return None
        try:
            return base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            return None
    content = args.get("content")
    if not isinstance(content, str):
        return None
    return content.encode("utf-8", errors="replace")


async def _mcp(tool: McpTool, args: dict[str, Any], bridge: Bridge) -> str:
    payload = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": tool.remote_name, "arguments": args},
    }
    merged = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", **tool.headers}
    try:
        body = json.dumps(payload).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError):
        return "mcp call failed"
    result = await bridge.http("POST", tool.url, merged, body)
    if not result.ok:
        return "mcp call failed"
    return result.body.decode("utf-8", errors="replace")
