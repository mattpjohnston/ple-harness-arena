"""Value-of-information ledger harness."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ple_arena.harnesses.ledger_voi.checkpoint import Decision, Memory, Snapshot, objective_of, step
from ple_arena.harnesses.ledger_voi.gates import GateReport, GateVerdict, evaluate
from ple_arena.harnesses.ledger_voi.ledger import parse_deliverables, parse_ledger
from ple_arena.harnesses.ledger_voi.tools import (
    builtin_tools,
    destination_confined,
    json_payloads,
    mcp_tools_from_body,
    rank_tools,
    stage_wheels,
)
from ple_arena.harnesses.ledger_voi.voi import VoiSample, marginal_gain
from ple_arena.interface import Bridge, Clock, HttpResult, ModelClient, ModelReply, Outcome, TaskMessage, ToolCall

_STOP_REMAINING_SEC = 30.0
_VOI_THRESHOLD = 1e-3
_VOI_WINDOW = 3
_TOOL_BUDGET = 16_384
_HISTORY_TAIL = 12
_TURN_BACKSTOP = 32
_ACCEPT = "application/json, text/event-stream"
_TOOL_TEXT = 8_000
_BUILTIN = {"write_file", "read_file", "exec", "finish"}
_MODEL_TRIES = 3


class _McpError(Exception):
    pass


@dataclass(frozen=True)
class _Remote:
    url: str
    session_id: str | None
    version: str | None


class LedgerVoiHarness:
    name = "ledger_voi"

    def __init__(
        self,
        wheel_source: Path | None = None,
        *,
        voi_threshold: float = _VOI_THRESHOLD,
        voi_window: int = _VOI_WINDOW,
        tool_budget: int = _TOOL_BUDGET,
        history_tail: int = _HISTORY_TAIL,
        turn_backstop: int = _TURN_BACKSTOP,
    ) -> None:
        if wheel_source is None:
            self.wheel_source = Path(__file__).resolve().parent / "wheels"
        else:
            self.wheel_source = wheel_source
        self.voi_threshold = voi_threshold
        self.voi_window = voi_window
        self.tool_budget = tool_budget
        self.history_tail = history_tail
        self.turn_backstop = turn_backstop

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        ledger = parse_ledger(task.instruction, task.limits)
        ledger_text = ledger.text()
        await bridge.log("ledger " + ledger_text)
        required = parse_deliverables(task.instruction, task.workdir)
        chunk = max(1, min(task.limits.max_write_bytes, 8_000_000))
        await stage_wheels(bridge, self.wheel_source, chunk=chunk)
        catalogue, remote = await _catalogue(task, bridge)
        seal_by = _seal_by(task)
        memory = Memory(sealed=None, best=None, accepts=0, rejects=0)
        report: GateReport | None = None
        samples: list[VoiSample] = []
        messages = _messages(task.instruction, ledger_text, memory, "none")
        _install_floor(messages, report, memory)
        for _ in range(self.turn_backstop):
            remaining = clock.remaining()
            if remaining is not None and remaining < _STOP_REMAINING_SEC:
                break
            offered = rank_tools(catalogue, _rank_query(report, memory), self.tool_budget)
            reply = await _complete(model, messages, offered, bridge)
            if reply is None:
                break
            await bridge.usage(reply.model, reply.input_tokens, reply.output_tokens, reply.cache_read_tokens)
            messages.append(_assistant(reply))
            finish, results = await _apply(task, bridge, reply.tool_calls, remote)
            tool_messages = _tool_messages(results)
            messages.extend(tool_messages)
            files = await _read_required(bridge, required)
            report = evaluate(files, required, ledger, task.instruction)
            gate_line = _gate_line(report)
            await bridge.log(gate_line)
            objective = objective_of(files)
            present = tuple((path, data) for path, data in files.items() if data is not None)
            memory, decision = step(memory, g=report.g, objective=objective, files=present)
            if not await _record(
                bridge,
                decision=decision,
                objective=objective,
                memory=memory,
                elapsed=clock.elapsed(),
                seal_by=seal_by,
            ):
                return Outcome(final_message=_summary(required, memory), error="rollback failed")
            _install_floor(messages, report, memory)
            _show_turn(messages, tool_messages, _turn_note(report, decision, finish))
            _trim_tail(messages, self.history_tail)
            samples.append(_sample(memory, len(reply.tool_calls)))
            gain = marginal_gain(samples, self.voi_window)
            if memory.best is not None and gain is not None and gain < self.voi_threshold:
                await bridge.log(f"voi stop gain={gain:g} threshold={self.voi_threshold:g}")
                break
            if _done(finish, memory, report, decision):
                return Outcome(final_message=_summary(required, memory), error=None)
            if finish:
                await bridge.log("refused done")
        files = await _read_required(bridge, required)
        report = evaluate(files, required, ledger, task.instruction)
        summary = _summary(required, memory)
        if memory.best is not None and not await _matches_snapshot(bridge, memory.best):
            return Outcome(final_message=summary, error="rollback failed")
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


def _sample(memory: Memory, tool_calls: int) -> VoiSample:
    objective = None if memory.best is None else memory.best.objective
    return VoiSample(objective, tool_calls)


def _failures(report: GateReport | None) -> tuple[GateVerdict, ...]:
    if report is None:
        return ()
    return tuple(item for item in report.verdicts if not item.passed)


def _rank_query(report: GateReport | None, memory: Memory) -> str:
    parts = ["objective none" if memory.best is None else f"objective {memory.best.objective:g}"]
    failed = _failures(report)
    if not failed:
        parts.append("gate none")
    else:
        for item in failed:
            parts.append(item.name)
            parts.append(item.detail)
    return " ".join(parts)


def _floor_text(report: GateReport | None, memory: Memory) -> str:
    lines = ["ledger-floor"]
    failed = _failures(report)
    if not failed:
        lines.append("gate-failure none")
    else:
        lines.extend(f"gate-failure {item.name} {item.detail}" for item in failed)
    if memory.best is None:
        lines.append("objective none")
    else:
        lines.append(f"objective {memory.best.objective:g}")
    if memory.sealed is None:
        lines.append("sealed no")
    else:
        lines.append(f"sealed {memory.sealed.objective:g}")
    return "\n".join(lines)


def _install_floor(messages: list[dict[str, Any]], report: GateReport | None, memory: Memory) -> None:
    content = _floor_text(report, memory)
    for message in messages:
        if str(message.get("content") or "").startswith("ledger-floor"):
            message["content"] = content
            return
    messages.insert(2, {"role": "user", "content": content})


def _floor_index(messages: list[dict[str, Any]]) -> int | None:
    for index, message in enumerate(messages):
        if str(message.get("content") or "").startswith("ledger-floor"):
            return index
    return None


def _trim_tail(messages: list[dict[str, Any]], tail: int) -> None:
    floor_at = _floor_index(messages)
    if floor_at is None:
        return
    rest = messages[floor_at + 1 :]
    kept = rest[-tail:] if tail > 0 else []
    messages[:] = [*messages[: floor_at + 1], *kept]


def _gate_line(report: GateReport) -> str:
    parts = [f"g={report.g}"]
    parts.extend(f"{item.name}={'pass' if item.passed else 'fail'}" for item in report.verdicts)
    return "gates " + " ".join(parts)


def _turn_note(report: GateReport, decision: Decision, refused: bool) -> str:
    lines = [_gate_line(report)]
    if decision is Decision.REJECT:
        lines.append("rollback")
    if refused:
        lines.append("refused done")
    return "\n".join(lines)


def _show_turn(messages: list[dict[str, Any]], tool_messages: list[dict[str, str]], note: str) -> None:
    if tool_messages:
        for message in tool_messages:
            message["content"] = f"{message['content']}\n{note}"
        return
    messages.append({"role": "user", "content": note})


async def _complete(
    model: ModelClient,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    bridge: Bridge,
) -> ModelReply | None:
    for _attempt in range(_MODEL_TRIES):
        try:
            return await model.complete(messages, tools=tools)
        except Exception as exc:
            await bridge.log(f"model error {type(exc).__name__}")
    return None


def _seal_by(task: TaskMessage) -> float:
    timeout = task.limits.agent_timeout_sec
    if timeout is None:
        return math.inf
    return 0.25 * float(timeout)


async def _catalogue(task: TaskMessage, bridge: Bridge) -> tuple[list[dict[str, Any]], dict[str, _Remote]]:
    base = builtin_tools()
    if not task.mcp_servers:
        return base, {}
    extra: list[dict[str, Any]] = []
    found: dict[str, _Remote] = {}
    for server in task.mcp_servers:
        try:
            tools, spec = await _server_tools(bridge, server.url)
        except _McpError:
            continue
        for tool in tools:
            name = _function_name(tool)
            if not name or name in _BUILTIN or name in found:
                continue
            found[name] = spec
            extra.append(tool)
    return [*base, *extra], found


async def _server_tools(bridge: Bridge, url: str) -> tuple[list[dict[str, Any]], _Remote]:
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
                "clientInfo": {"name": "ledger_voi", "version": "0.1.0"},
            },
        },
        None,
    )
    session = _session_id(initialized.headers)
    version = _protocol_version(initialized.body)
    spec = _Remote(url, session, version)
    await _post(bridge, url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session, version)
    listed = await _post(bridge, url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, session, version)
    return mcp_tools_from_body(listed.body), spec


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
        if key.lower() == "mcp-session-id" and _header_value(value):
            return value
    return None


def _protocol_version(body: bytes) -> str | None:
    for payload in json_payloads(body):
        result = payload.get("result")
        if not isinstance(result, dict):
            continue
        version = result.get("protocolVersion")
        if isinstance(version, str) and _header_value(version):
            return version
    return None


def _header_value(value: str) -> str | None:
    if not value or "\x00" in value:
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return value


def _function_name(tool: dict[str, Any]) -> str | None:
    function = tool.get("function")
    if not isinstance(function, dict):
        return None
    name = function.get("name")
    if isinstance(name, str) and name:
        return name
    return None


def _assistant(reply: ModelReply) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": reply.content or ""}
    if reply.tool_calls:
        message["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments},
            }
            for call in reply.tool_calls
        ]
    return message


def _tool_messages(results: list[tuple[str, str]]) -> list[dict[str, str]]:
    return [{"role": "tool", "tool_call_id": call_id, "content": text} for call_id, text in results]


async def _apply(
    task: TaskMessage,
    bridge: Bridge,
    calls: tuple[ToolCall, ...],
    remote: dict[str, _Remote],
) -> tuple[bool, list[tuple[str, str]]]:
    finish = False
    results: list[tuple[str, str]] = []
    for call in calls:
        args = _arguments(call.arguments)
        if call.name == "write_file":
            text = "wrote" if await _write(task, bridge, args) else "rejected"
        elif call.name == "read_file":
            text = await _read_text(bridge, args)
        elif call.name == "exec":
            text = await _exec_text(bridge, args)
        elif call.name == "finish":
            finish = True
            text = "finish"
        elif call.name in remote:
            text = await _call_remote(bridge, remote[call.name], call.name, args)
        else:
            text = "unknown tool"
        results.append((call.id or call.name, text[:_TOOL_TEXT]))
    return finish, results


async def _call_remote(bridge: Bridge, spec: _Remote, name: str, args: dict[str, Any]) -> str:
    try:
        result = await _post(
            bridge,
            spec.url,
            {
                "jsonrpc": "2.0",
                "id": name,
                "method": "tools/call",
                "params": {"name": name, "arguments": args},
            },
            spec.session_id,
            spec.version,
        )
    except _McpError as exc:
        return str(exc)
    return result.body.decode("utf-8", errors="replace")


async def _read_text(bridge: Bridge, args: dict[str, Any]) -> str:
    path = args.get("path")
    if not isinstance(path, str) or not _text_ok(path):
        await bridge.log("cost rejected read")
        return "rejected"
    try:
        data = await bridge.read_file(path)
    except (OSError, UnicodeError, ValueError):
        await bridge.log("cost rejected read")
        return "rejected"
    if data is None:
        return "missing"
    return data.decode("utf-8", errors="replace")


async def _exec_text(bridge: Bridge, args: dict[str, Any]) -> str:
    command = args.get("command")
    if not isinstance(command, str) or not _text_ok(command):
        await bridge.log("cost rejected exec")
        return "rejected"
    try:
        result = await bridge.exec(command)
    except (OSError, UnicodeError, ValueError):
        await bridge.log("cost rejected exec")
        return "rejected"
    return result.output


async def _write(task: TaskMessage, bridge: Bridge, args: dict[str, Any]) -> bool:
    path = args.get("path")
    content = args.get("content")
    if not isinstance(path, str) or not isinstance(content, str) or not _text_ok(path) or not _text_ok(content):
        return False
    workdir = task.workdir.rstrip("/") or "/"
    normalized = _normalize(path, workdir)
    if not _write_allowed(normalized, workdir) or normalized == workdir:
        return False
    try:
        if not await destination_confined(bridge, normalized, workdir=workdir):
            return False
        return await bridge.write_file(normalized, content.encode("utf-8"))
    except (IsADirectoryError, OSError, UnicodeError, ValueError):
        return False


def _text_ok(value: str) -> bool:
    if "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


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
    return _under(path, workdir) and not path.lower().endswith(".whl")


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


async def _matches_snapshot(bridge: Bridge, snapshot: Snapshot) -> bool:
    for path, content in snapshot.files:
        if await bridge.read_file(path) != content:
            return False
    return True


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
) -> bool:
    if decision is Decision.HOLD:
        return True
    if decision is Decision.SEAL and memory.sealed is not None:
        label = "untimed" if math.isinf(seal_by) else str(int(seal_by))
        late = " late" if elapsed > seal_by else ""
        await bridge.log(f"sealed objective={memory.sealed.objective:g} seal_by={label} elapsed={elapsed:g}{late}")
        return True
    if decision is Decision.ACCEPT and objective is not None:
        await bridge.log(f"checkpoint accept objective={objective:g}")
        return True
    if decision is Decision.REJECT:
        shown = "none" if objective is None else f"{objective:g}"
        await bridge.log(f"checkpoint reject objective={shown}")
        if memory.best is None:
            return True
        for path, content in memory.best.files:
            wrote = await bridge.write_file(path, content)
            seen = await bridge.read_file(path)
            if not wrote or seen != content:
                await bridge.log("rollback failed")
                return False
    return True
