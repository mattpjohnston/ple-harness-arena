"""Copy the toolkit into the task, let the model call it, and refuse a failing finish."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from ple_arena.harnesses.grok_hybrid.office import render_deliverable
from ple_arena.harnesses.grok_hybrid.plan import CheckKind, CheckSpec, normalize_path, parse_checks, with_check
from ple_arena.harnesses.grok_hybrid.ple_diag.deliverable import draft_bytes
from ple_arena.harnesses.grok_hybrid.runtime import out_of_time, report_usage, write_chunked
from ple_arena.interface import Bridge, Clock, ExecResult, ModelClient, ModelReply, Outcome, TaskMessage, ToolCall

_STOP_MARGIN_SEC = 90.0
_MAX_TURNS = 24
_READ_CAP = 12_000
_TOOL_KINDS: dict[str, CheckKind] = {
    "check_units": "units",
    "check_mesh": "mesh",
    "check_stability": "stability",
    "check_deliverable": "deliverable",
}

_SYSTEM = """You solve one physical-engineering task in the workdir.
The package .diagnostics/ple_diag checks units, 2D mesh quality, solver stability, and deliverable files.
Call check_units, check_mesh, check_stability, or check_deliverable on each file the task depends on.
write_file and read_file move UTF-8 files. exec runs a shell command.
finish ends the task. It is refused while a required check fails. Fix the files and call finish again.
A mesh file is JSON. Each element has 3 or 4 nodes as [x, y] pairs.
Optional limits are max_aspect, max_skew, target_size, and size_tol.
A units file is JSON. Each item has a quantity and a dimension, or an op of add, sub, mul, or div with left and right.
A stability file is JSON with a residuals list. Optional dt, dx, speed, and cfl_limit test abs(speed) * dt / dx.
check_deliverable opens .md, .txt, .csv, .json, .docx, and .xlsx files.
"""


def _string_prop(description: str) -> dict[str, str]:
    return {"type": "string", "description": description}


def _tool(name: str, description: str, properties: dict[str, dict[str, str]], required: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


_TOOLS: list[dict[str, Any]] = [
    _tool(
        "write_file",
        "Write a UTF-8 file in the task workdir.",
        {"path": _string_prop("Path relative to the workdir."), "content": _string_prop("UTF-8 text.")},
        ["path", "content"],
    ),
    _tool(
        "read_file",
        "Read a UTF-8 file from the task workdir.",
        {"path": _string_prop("Path relative to the workdir.")},
        ["path"],
    ),
    _tool(
        "exec",
        "Run a bash command in the task workdir.",
        {"command": _string_prop("The command.")},
        ["command"],
    ),
    _tool(
        "check_units",
        "Check a JSON units file.",
        {"path": _string_prop("Path of the units JSON file.")},
        ["path"],
    ),
    _tool(
        "check_mesh",
        "Check a JSON mesh of 2D triangles and quads.",
        {"path": _string_prop("Path of the mesh JSON file.")},
        ["path"],
    ),
    _tool(
        "check_stability",
        "Check residual trend and an optional CFL bound.",
        {"path": _string_prop("Path of the stability JSON file.")},
        ["path"],
    ),
    _tool(
        "check_deliverable",
        "Open a .md, .txt, .csv, .json, .docx, or .xlsx deliverable.",
        {"path": _string_prop("Path of the deliverable.")},
        ["path"],
    ),
    _tool(
        "finish",
        "Finish the task. Refused while a required check fails.",
        {"summary": _string_prop("Short summary of the files you wrote.")},
        [],
    ),
]


async def run_diagnostics(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
    try:
        await _install(bridge, task)
        checks = parse_checks(task.instruction)
        await _draft(bridge, task, checks)
    except RuntimeError as exc:
        return Outcome(final_message=str(exc), error=str(exc))
    if out_of_time(clock, _STOP_MARGIN_SEC):
        return Outcome(final_message=_time_message(checks))

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": task.instruction},
    ]
    last_detail = "The diagnostic gate did not run."
    for _turn in range(_MAX_TURNS):
        if out_of_time(clock, _STOP_MARGIN_SEC):
            return Outcome(final_message=_time_message(checks))
        reply = await model.complete(messages, tools=_TOOLS)
        await report_usage(bridge, reply)
        messages.append(_assistant(reply))
        if not reply.tool_calls:
            await _apply_reply(bridge, task, checks, reply.content or "")
            passed, last_detail = await _finish_gate(bridge, task, checks, reply.content or "")
            if passed:
                return Outcome(final_message=last_detail)
            messages.append({"role": "user", "content": last_detail})
            continue
        ordinary = [call for call in reply.tool_calls if call.name != "finish"]
        finishes = [call for call in reply.tool_calls if call.name == "finish"]
        for call in ordinary:
            text, checks = await _dispatch_tool(bridge, task, checks, call)
            messages.append(_tool_result(call.id, text))
        if not finishes:
            continue
        summary = _finish_summary(finishes[-1], reply.content or "")
        passed, last_detail = await _finish_gate(bridge, task, checks, summary)
        if passed:
            return Outcome(final_message=last_detail)
        for call in finishes:
            messages.append(_tool_result(call.id, last_detail))
    return Outcome(
        final_message=f"Stopped after {_MAX_TURNS} model calls.\n{last_detail}",
        error="diagnostic gate still failing after the turn cap",
    )


async def _must_write(bridge: Bridge, path: str, data: bytes, limit: int) -> None:
    if not await write_chunked(bridge, path, data, limit):
        msg = f"write failed: {path}" if limit >= 1 else "max_write_bytes is below 1"
        raise RuntimeError(msg)


async def _apply_reply(bridge: Bridge, task: TaskMessage, checks: tuple[CheckSpec, ...], content: str) -> None:
    for spec in checks:
        if spec.kind != "deliverable":
            continue
        existing = await bridge.read_file(spec.path)
        draft = draft_bytes(Path(spec.path).suffix)
        if existing and existing != draft:
            continue
        data = render_deliverable(spec.path, content, task.instruction)
        if data is None:
            continue
        await _must_write(bridge, spec.path, data, task.limits.max_write_bytes)


def _toolkit_files() -> tuple[tuple[str, bytes], ...]:
    root = Path(__file__).resolve().parent / "ple_diag"
    files: list[tuple[str, bytes]] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        files.append((f".diagnostics/ple_diag/{rel}", path.read_bytes()))
    return tuple(files)


async def _install(bridge: Bridge, task: TaskMessage) -> None:
    limit = task.limits.max_write_bytes
    for dest, data in _toolkit_files():
        await _must_write(bridge, dest, data, limit)
    await bridge.log("copied diagnostics toolkit")


async def _draft(bridge: Bridge, task: TaskMessage, checks: tuple[CheckSpec, ...]) -> None:
    limit = task.limits.max_write_bytes
    for spec in checks:
        if spec.kind != "deliverable":
            continue
        existing = await bridge.read_file(spec.path)
        if existing:
            continue
        data = draft_bytes(Path(spec.path).suffix)
        if data is None:
            continue
        await _must_write(bridge, spec.path, data, limit)


def _time_message(checks: tuple[CheckSpec, ...]) -> str:
    return f"Time left is below the stop margin. Deliverables: {_deliverable_paths(checks)}."


def _deliverable_paths(checks: tuple[CheckSpec, ...]) -> str:
    paths = [spec.path for spec in checks if spec.kind == "deliverable"]
    return ", ".join(paths) if paths else "(none)"


async def _finish_gate(
    bridge: Bridge,
    task: TaskMessage,
    checks: tuple[CheckSpec, ...],
    summary: str,
) -> tuple[bool, str]:
    passed, stdout = await _run_gate(bridge, task, checks)
    await bridge.log(f"diagnostics gate ok={passed}")
    if passed:
        return True, _passed_message(summary, checks, stdout)
    return False, _refused_message(stdout)


async def _run_gate(bridge: Bridge, task: TaskMessage, checks: tuple[CheckSpec, ...]) -> tuple[bool, str]:
    payload = {"checks": [{"kind": spec.kind, "path": spec.path} for spec in checks]}
    await _must_write(
        bridge,
        ".diagnostics/gate-plan.json",
        json.dumps(payload).encode(),
        task.limits.max_write_bytes,
    )
    result = await bridge.exec(
        _cli_command(["gate", "--plan", ".diagnostics/gate-plan.json"]),
        timeout_sec=task.limits.exec_timeout_sec,
    )
    return _interpret(result)


def _cli_command(args: list[str]) -> str:
    quoted = " ".join(shlex.quote(arg) for arg in args)
    return f"PYTHONPATH=.diagnostics python3 -m ple_diag {quoted}"


def _interpret(result: ExecResult) -> tuple[bool, str]:
    if result.timed_out:
        return False, "Diagnostic command timed out."
    text = result.output.strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        detail = text or f"diagnostic command exited {result.exit_code}"
        return False, detail
    if not isinstance(data, dict):
        return False, text
    return data.get("ok") is True and result.exit_code == 0, text


def _passed_message(summary: str, checks: tuple[CheckSpec, ...], stdout: str) -> str:
    lines = [
        "Diagnostics passed.",
        f"Deliverables: {_deliverable_paths(checks)}.",
        _finding_lines(stdout),
    ]
    if summary.strip():
        lines.append(summary.strip())
    return "\n".join(lines)


def _refused_message(stdout: str) -> str:
    return f"Diagnostic gate refused finish.\n{_finding_lines(stdout)}"


def _finding_lines(stdout: str) -> str:
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return stdout.strip()
    if not isinstance(data, dict):
        return stdout.strip()
    raw_findings = data.get("findings")
    if not isinstance(raw_findings, list):
        return stdout.strip()
    lines: list[str] = []
    for item in raw_findings:
        if not isinstance(item, dict):
            continue
        mark = "pass" if item.get("ok") is True else "fail"
        lines.append(f"{mark} {item.get('name')}: {item.get('detail')}")
    return "\n".join(lines) if lines else stdout.strip()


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


def _tool_result(call_id: str, text: str) -> dict[str, str]:
    return {"role": "tool", "tool_call_id": call_id, "content": text}


def _finish_summary(call: ToolCall, content: str) -> str:
    summary = _object_args(call).get("summary")
    if isinstance(summary, str) and summary.strip():
        return summary
    return content


async def _dispatch_tool(
    bridge: Bridge,
    task: TaskMessage,
    checks: tuple[CheckSpec, ...],
    call: ToolCall,
) -> tuple[str, tuple[CheckSpec, ...]]:
    kind = _TOOL_KINDS.get(call.name)
    if kind is not None:
        return await _run_check_tool(bridge, task, checks, call, kind)
    if call.name == "write_file":
        return await _write_tool(bridge, task, call), checks
    if call.name == "read_file":
        return await _read_tool(bridge, call), checks
    if call.name == "exec":
        return await _exec_tool(bridge, task, call), checks
    return f"unknown tool {call.name}", checks


async def _run_check_tool(
    bridge: Bridge,
    task: TaskMessage,
    checks: tuple[CheckSpec, ...],
    call: ToolCall,
    kind: CheckKind,
) -> tuple[str, tuple[CheckSpec, ...]]:
    path = _object_args(call).get("path")
    if not isinstance(path, str):
        return f"{call.name} needs a path", checks
    rel = normalize_path(path)
    if not rel:
        return f"{call.name} needs a path inside the workdir", checks
    checks = with_check(checks, kind, rel)
    result = await bridge.exec(
        _cli_command([kind, "--path", rel]),
        timeout_sec=task.limits.exec_timeout_sec,
    )
    _passed, stdout = _interpret(result)
    return _finding_lines(stdout), checks


async def _write_tool(bridge: Bridge, task: TaskMessage, call: ToolCall) -> str:
    args = _object_args(call)
    path = args.get("path")
    content = args.get("content")
    if not isinstance(path, str) or not isinstance(content, str):
        return "write_file needs path and content"
    rel = normalize_path(path)
    if not rel:
        return "write_file needs a path inside the workdir"
    try:
        await _must_write(bridge, rel, content.encode(), task.limits.max_write_bytes)
    except RuntimeError as exc:
        return str(exc)
    return f"wrote {rel}"


async def _read_tool(bridge: Bridge, call: ToolCall) -> str:
    path = _object_args(call).get("path")
    if not isinstance(path, str):
        return "read_file needs a path"
    rel = normalize_path(path)
    if not rel:
        return "read_file needs a path inside the workdir"
    data = await bridge.read_file(rel)
    if data is None:
        return "missing"
    text = data.decode("utf-8", errors="replace")
    if len(text) > _READ_CAP:
        return text[:_READ_CAP] + "\ntruncated"
    return text


async def _exec_tool(bridge: Bridge, task: TaskMessage, call: ToolCall) -> str:
    command = _object_args(call).get("command")
    if not isinstance(command, str) or not command.strip():
        return "exec needs a command"
    result = await bridge.exec(command, timeout_sec=task.limits.exec_timeout_sec)
    body = result.output
    if len(body) > _READ_CAP:
        body = body[:_READ_CAP] + "\ntruncated"
    status = "timed out" if result.timed_out else f"exit {result.exit_code}"
    return f"{status}\n{body}"


def _object_args(call: ToolCall) -> dict[str, object]:
    try:
        data = json.loads(call.arguments or "{}")
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): value for key, value in data.items()}
