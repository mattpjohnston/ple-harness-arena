"""Constraint ledger harness."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from ple_arena.harnesses.constraint_ledger.checkpoint import Decision, Memory, objective_of, step
from ple_arena.harnesses.constraint_ledger.gates import GateReport, evaluate
from ple_arena.harnesses.constraint_ledger.ledger import parse_deliverables, parse_ledger
from ple_arena.harnesses.constraint_ledger.tools import (
    builtin_tools,
    mcp_tools_from_body,
    prune_tools,
    stage_wheels,
)
from ple_arena.interface import Bridge, Clock, HttpResult, ModelClient, Outcome, TaskMessage, ToolCall

_MAX_TURNS = 4
_STOP_REMAINING_SEC = 30.0
_ACCEPT = "application/json, text/event-stream"
_WHEELS = "/tmp/.wheels"


class _McpError(Exception):
    pass


class ConstraintLedgerHarness:
    name = "constraint_ledger"

    def __init__(self, wheel_source: Path | None = None) -> None:
        if wheel_source is None:
            self.wheel_source = Path(__file__).resolve().parent / "wheels"
        else:
            self.wheel_source = wheel_source

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        ledger = parse_ledger(task.instruction, task.limits)
        ledger_text = ledger.text()
        await bridge.log("ledger " + ledger_text)
        required = parse_deliverables(task.instruction, task.workdir)
        await stage_wheels(bridge, self.wheel_source)
        catalogue = await _catalogue(task, bridge)
        seal_by = _seal_by(task)
        memory = Memory(sealed=None, best=None, accepts=0, rejects=0)
        gate_line = "none"
        for _ in range(_MAX_TURNS):
            remaining = clock.remaining()
            if remaining is not None and remaining < _STOP_REMAINING_SEC:
                break
            messages = _messages(task.instruction, ledger_text, memory, gate_line)
            reply = await model.complete(messages, tools=catalogue)
            await bridge.usage(reply.model, reply.input_tokens, reply.output_tokens, reply.cache_read_tokens)
            finish = await _apply(task, bridge, reply.tool_calls)
            files = await _read_required(bridge, required)
            report = evaluate(files, required, ledger, task.instruction)
            gate_line = _gate_line(report)
            await bridge.log(gate_line)
            objective = objective_of(files)
            present = tuple((path, data) for path, data in files.items() if data is not None)
            memory, decision = step(memory, g=report.g, objective=objective, files=present)
            await _record(
                bridge,
                decision=decision,
                objective=objective,
                memory=memory,
                elapsed=clock.elapsed(),
                seal_by=seal_by,
            )
            if _done(finish, memory, report, decision):
                return Outcome(final_message=_summary(required, memory), error=None)
            if finish:
                await bridge.log("refused done")
        files = await _read_required(bridge, required)
        report = evaluate(files, required, ledger, task.instruction)
        summary = _summary(required, memory)
        if report.g == 1 and memory.sealed is not None:
            return Outcome(final_message=summary, error=None)
        return Outcome(final_message=summary, error="G=0; refused done")


def _done(finish: bool, memory: Memory, report: GateReport, decision: Decision) -> bool:
    return finish and memory.sealed is not None and report.g == 1 and decision is not Decision.REJECT


def _messages(instruction: str, ledger_text: str, memory: Memory, gate_line: str) -> list[dict[str, Any]]:
    state = "unsealed" if memory.sealed is None else f"sealed objective={memory.sealed.objective:g}"
    system = (
        "Satisfy the ledger. Write every required file. "
        "Put objective: <number> in a deliverable. A higher number is kept. A lower number is discarded.\n"
        + ledger_text
    )
    user = f"{instruction}\n\n{ledger_text}\n{state}\n{gate_line}"
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _summary(required: tuple[str, ...], memory: Memory) -> str:
    paths = ", ".join(required) if required else "(none)"
    objective = "none" if memory.best is None else f"{memory.best.objective:g}"
    return f"Deliverables: {paths}. Best objective: {objective}."


def _gate_line(report: GateReport) -> str:
    parts = [f"g={report.g}"]
    parts.extend(f"{item.name}={'pass' if item.passed else 'fail'}" for item in report.verdicts)
    return "gates " + " ".join(parts)


def _seal_by(task: TaskMessage) -> float:
    timeout = task.limits.agent_timeout_sec
    if timeout is None:
        return math.inf
    return 0.25 * float(timeout)


async def _catalogue(task: TaskMessage, bridge: Bridge) -> list[dict[str, Any]]:
    base = builtin_tools()
    if not task.mcp_servers:
        return base
    remote: list[dict[str, Any]] = []
    for server in task.mcp_servers:
        try:
            remote.extend(await _server_tools(bridge, server.url))
        except _McpError:
            continue
    return prune_tools([*base, *remote])


async def _server_tools(bridge: Bridge, url: str) -> list[dict[str, Any]]:
    initialized = await _post(
        bridge,
        url,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "constraint_ledger", "version": "0.1.0"},
            },
        },
        None,
    )
    session = _session_id(initialized.headers)
    version = _protocol_version(initialized.body)
    await _post(bridge, url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session, version)
    listed = await _post(bridge, url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, session, version)
    return mcp_tools_from_body(listed.body)


async def _post(
    bridge: Bridge,
    url: str,
    payload: dict[str, Any],
    session: str | None,
    version: str | None = None,
) -> HttpResult:
    headers = {"Accept": _ACCEPT, "Content-Type": "application/json"}
    if session:
        headers["Mcp-Session-Id"] = session
    if version:
        headers["MCP-Protocol-Version"] = version
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    result = await bridge.http("POST", url, headers=headers, body=body)
    if not result.ok:
        raise _McpError(result.error or "mcp http failed")
    return result


def _session_id(headers: dict[str, str]) -> str | None:
    for key, value in headers.items():
        if key.lower() == "mcp-session-id" and value:
            return value
    return None


def _protocol_version(body: bytes) -> str | None:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None
    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, dict):
        return None
    version = result.get("protocolVersion")
    if isinstance(version, str) and version:
        return version
    return None


async def _apply(task: TaskMessage, bridge: Bridge, calls: tuple[ToolCall, ...]) -> bool:
    finish = False
    for call in calls:
        args = _arguments(call.arguments)
        if call.name == "write_file":
            await _write(task, bridge, args)
        elif call.name == "read_file":
            path = args.get("path")
            if isinstance(path, str):
                await bridge.read_file(path)
        elif call.name == "exec":
            command = args.get("command")
            if isinstance(command, str):
                await bridge.exec(command)
        elif call.name == "finish":
            finish = True
    return finish


async def _write(task: TaskMessage, bridge: Bridge, args: dict[str, Any]) -> None:
    path = args.get("path")
    content = args.get("content")
    if not isinstance(path, str) or not isinstance(content, str):
        return
    workdir = task.workdir.rstrip("/") or "/"
    normalized = _normalize(path, workdir)
    if not _write_allowed(normalized, workdir):
        return
    await bridge.write_file(normalized, content.encode("utf-8"))


def _normalize(path: str, workdir: str) -> str:
    text = path.replace("\\", "/")
    if not text.startswith("/"):
        text = f"{workdir.rstrip('/')}/{text}"
    pieces: list[str] = []
    for piece in text.split("/"):
        if piece in ("", "."):
            continue
        if piece == "..":
            if pieces:
                pieces.pop()
            continue
        pieces.append(piece)
    return "/" + "/".join(pieces)


def _write_allowed(path: str, workdir: str) -> bool:
    if _under(path, workdir):
        return not path.endswith(".whl")
    return _under(path, _WHEELS)


def _under(path: str, root: str) -> bool:
    root = root.rstrip("/") or "/"
    return path == root or path.startswith(f"{root}/")


def _arguments(raw: str) -> dict[str, Any]:
    try:
        loaded = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {}
    if isinstance(loaded, dict):
        return loaded
    return {}


async def _read_required(bridge: Bridge, required: tuple[str, ...]) -> dict[str, bytes | None]:
    files: dict[str, bytes | None] = {}
    for path in required:
        files[path] = await bridge.read_file(path)
    return files


async def _record(
    bridge: Bridge,
    *,
    decision: Decision,
    objective: float | None,
    memory: Memory,
    elapsed: float,
    seal_by: float,
) -> None:
    if decision is Decision.HOLD:
        return
    if decision is Decision.SEAL and memory.sealed is not None:
        label = "untimed" if math.isinf(seal_by) else str(int(seal_by))
        late = " late" if elapsed > seal_by else ""
        await bridge.log(f"sealed objective={memory.sealed.objective:g} seal_by={label} elapsed={elapsed:g}{late}")
        return
    if decision is Decision.ACCEPT and objective is not None:
        await bridge.log(f"checkpoint accept objective={objective:g}")
        return
    if decision is Decision.REJECT:
        shown = "none" if objective is None else f"{objective:g}"
        await bridge.log(f"checkpoint reject objective={shown}")
        if memory.best is not None:
            for path, content in memory.best.files:
                await bridge.write_file(path, content)
