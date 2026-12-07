"""Run diagnostics in the harness outside solver writes and refuse a failing finish."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ple_arena.harnesses.grok_hybrid.catalogue import (
    SEARCH_NAME,
    CatalogueTool,
    prune_catalogue,
    public_names,
    search_hits,
)
from ple_arena.harnesses.grok_hybrid.checkpoint import (
    BaselineCheckpoint,
    baseline_deadline,
    capture_existing,
    restore_baseline,
    write_guarded,
)
from ple_arena.harnesses.grok_hybrid.heartbeat import cancelled, complete_with_heartbeat
from ple_arena.harnesses.grok_hybrid.mcp_client import CatalogueSnapshot, McpClient, call_tool, load_catalogue
from ple_arena.harnesses.grok_hybrid.office import render_deliverable
from ple_arena.harnesses.grok_hybrid.plan import CheckKind, CheckSpec, normalize_path, parse_plan, with_check
from ple_arena.harnesses.grok_hybrid.ple_diag.deliverable import check_deliverable_bytes, draft_bytes
from ple_arena.harnesses.grok_hybrid.ple_diag.mesh import MeshLimits, check_mesh_data, parse_mesh_limits
from ple_arena.harnesses.grok_hybrid.ple_diag.report import Finding, Report
from ple_arena.harnesses.grok_hybrid.ple_diag.stability import (
    StabilityLimits,
    check_stability_data,
    parse_stability_limits,
)
from ple_arena.harnesses.grok_hybrid.ple_diag.units import check_units_data
from ple_arena.harnesses.grok_hybrid.runtime import (
    DIAGNOSTIC_STOP_MARGIN_SEC,
    PROTOCOL_READ_LIMIT,
    out_of_time,
    report_usage,
    task_shell,
    write_chunked,
)
from ple_arena.harnesses.grok_hybrid.toolbelt import _forbidden, missing_solver_module, stage_named_packages
from ple_arena.harnesses.grok_hybrid.verify import Verification, verify_bytes
from ple_arena.interface import Bridge, Clock, ModelClient, ModelReply, Outcome, TaskMessage, ToolCall

_STOP_MARGIN_SEC = DIAGNOSTIC_STOP_MARGIN_SEC
_MAX_TURNS = 24
_READ_CAP = 12_000
_AUTO_RENDER_SUFFIXES: frozenset[str] = frozenset({".json", ".docx", ".xlsx"})
_TOOL_KINDS: dict[str, CheckKind] = {
    "check_units": "units",
    "check_mesh": "mesh",
    "check_stability": "stability",
    "check_deliverable": "deliverable",
}

_SYSTEM = """You solve one physical-engineering task in the workdir.
Call check_units, check_mesh, check_stability, or check_deliverable on each file the task depends on.
The harness runs the verifier and enforces required limits outside the workdir.
write_file and read_file move UTF-8 files. exec runs a shell command.
exec puts .wheels/site on PYTHONPATH so a staged solver imports from the task, not from the harness.
Write UTF-8 deliverables with write_file.
finish ends the task. It is refused until requested deliverables pass format checks and required diagnostics pass.
Fix failing files and call finish again.
A mesh file is JSON. Each element has 3 or 4 nodes as [x, y] pairs.
A units file is JSON. Each item has a quantity and a dimension, or an op of add, sub, mul, or div with left and right.
A stability file is JSON with a residuals list. Optional dt, dx, and speed test abs(speed) * dt / dx against CFL.
check_deliverable checks file format for text, Office, pdf, and ifc deliverables and rejects draft placeholders.
"""


@dataclass(frozen=True)
class TrustedLimits:
    mesh: dict[str, MeshLimits]
    stability: dict[str, StabilityLimits]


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
        "Open a text, Office, pdf, or ifc deliverable.",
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


async def write_initial_drafts(bridge: Bridge, task: TaskMessage) -> None:
    plan = parse_plan(task.instruction, task.workdir)
    await _draft(bridge, task, plan.checks)


async def run_diagnostics(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
    try:
        await _install(bridge, task)
        plan = parse_plan(task.instruction, task.workdir)
        checks = plan.checks
        input_paths = frozenset(plan.inputs)
        trusted = await _capture_limits(bridge, checks)
        await _draft(bridge, task, checks)
    except RuntimeError as exc:
        return Outcome(final_message=str(exc), error=str(exc))
    checkpoint = BaselineCheckpoint(
        tuple(spec.path for spec in checks if spec.kind == "deliverable"),
        baseline_deadline(clock, task.limits.agent_timeout_sec),
    )
    await capture_existing(bridge, checkpoint)
    client = McpClient()
    catalogue = await load_catalogue(bridge, task.mcp_servers, client)
    pinned: set[str] = set()
    return await _run_turns(
        task,
        bridge,
        model,
        clock,
        checks=checks,
        input_paths=input_paths,
        trusted=trusted,
        checkpoint=checkpoint,
        catalogue=catalogue,
        pinned=pinned,
        client=client,
    )


async def _run_turns(
    task: TaskMessage,
    bridge: Bridge,
    model: ModelClient,
    clock: Clock,
    *,
    checks: tuple[CheckSpec, ...],
    input_paths: frozenset[str],
    trusted: TrustedLimits,
    checkpoint: BaselineCheckpoint,
    catalogue: CatalogueSnapshot,
    pinned: set[str],
    client: McpClient,
) -> Outcome:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": task.instruction},
    ]
    last_detail = "The diagnostic gate did not run."
    for _turn in range(_MAX_TURNS):
        reply = await _next_reply(
            task,
            bridge,
            model,
            clock,
            messages,
            checkpoint=checkpoint,
            catalogue=catalogue,
            pinned=pinned,
        )
        if reply is None or cancelled(clock):
            return await _halt_outcome(bridge, task, checks, checkpoint, clock)
        await report_usage(bridge, reply)
        messages.append(_assistant(reply))
        if not reply.tool_calls:
            await _apply_reply(bridge, task, checks, reply.content or "", checkpoint)
            passed, last_detail = await _finish_gate(bridge, checks, trusted, reply.content or "")
            if passed:
                return Outcome(final_message=last_detail)
            messages.append({"role": "user", "content": last_detail})
            continue
        ordinary = [call for call in reply.tool_calls if call.name != "finish"]
        finishes = [call for call in reply.tool_calls if call.name == "finish"]
        for call in ordinary:
            if cancelled(clock):
                return await _halt_outcome(bridge, task, checks, checkpoint, clock)
            text, checks = await _dispatch_tool(
                bridge,
                task,
                checks,
                trusted,
                call,
                input_paths=input_paths,
                checkpoint=checkpoint,
                catalogue=catalogue,
                pinned=pinned,
                client=client,
                clock=clock,
            )
            messages.append(_tool_result(call.id, text))
        if not finishes:
            continue
        if cancelled(clock):
            return await _halt_outcome(bridge, task, checks, checkpoint, clock)
        summary = _finish_summary(finishes[-1], reply.content or "")
        passed, last_detail = await _finish_gate(bridge, checks, trusted, summary)
        if passed:
            return Outcome(final_message=last_detail)
        for call in finishes:
            messages.append(_tool_result(call.id, last_detail))
    return Outcome(
        final_message=f"Stopped after {_MAX_TURNS} model calls.\n{last_detail}",
        error="diagnostic gate still failing after the turn cap",
    )


async def _next_reply(
    task: TaskMessage,
    bridge: Bridge,
    model: ModelClient,
    clock: Clock,
    messages: list[dict[str, Any]],
    *,
    checkpoint: BaselineCheckpoint,
    catalogue: CatalogueSnapshot,
    pinned: set[str],
) -> ModelReply | None:
    if _stop_now(clock):
        return None
    if checkpoint.optimisation_blocked(clock.elapsed()) and not checkpoint.prompted:
        checkpoint.prompted = True
        messages.append({"role": "user", "content": _checkpoint_message(checkpoint)})
    tools = [
        *_TOOLS,
        *prune_catalogue(catalogue.tools, _step_query(task.instruction, messages), pinned=tuple(pinned)).tools,
    ]
    return await complete_with_heartbeat(model, messages, tools, clock, bridge)


async def _halt_outcome(
    bridge: Bridge,
    task: TaskMessage,
    checks: tuple[CheckSpec, ...],
    checkpoint: BaselineCheckpoint,
    clock: Clock,
) -> Outcome:
    return await _stopped(bridge, task, checks, checkpoint, clock)


async def _must_write(
    bridge: Bridge,
    path: str,
    data: bytes,
    limit: int,
    checkpoint: BaselineCheckpoint | None = None,
) -> None:
    if checkpoint is None:
        wrote = await write_chunked(bridge, path, data, limit)
    else:
        wrote = await write_guarded(bridge, checkpoint, path, data, limit)
    if not wrote:
        msg = f"write failed: {path}" if limit >= 1 else "max_write_bytes is below 1"
        raise RuntimeError(msg)


def _stop_now(clock: Clock) -> bool:
    return cancelled(clock) or out_of_time(clock, _STOP_MARGIN_SEC)


async def _stopped(
    bridge: Bridge,
    task: TaskMessage,
    checks: tuple[CheckSpec, ...],
    checkpoint: BaselineCheckpoint,
    clock: Clock,
) -> Outcome:
    if not cancelled(clock):
        await restore_baseline(bridge, checkpoint, task.limits.max_write_bytes)
    if checkpoint.sealed():
        return Outcome(final_message=_cancel_message(checks))
    return Outcome(final_message=_time_message(checks))


def _step_query(instruction: str, messages: list[dict[str, Any]]) -> str:
    parts = [instruction]
    for message in messages[-6:]:
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            parts.append(content)
    return "\n".join(parts)


def _checkpoint_message(checkpoint: BaselineCheckpoint) -> str:
    listed = ", ".join(checkpoint.paths) if checkpoint.paths else "(none yet)"
    return (
        "The 1.5 hour baseline is due. Write each deliverable now, before any further optimisation. "
        f"Deliverables: {listed}."
    )


def _cancel_message(checks: tuple[CheckSpec, ...]) -> str:
    return f"Cancelled. Kept the validated baseline. Deliverables: {_deliverable_paths(checks)}."


async def _apply_reply(
    bridge: Bridge,
    task: TaskMessage,
    checks: tuple[CheckSpec, ...],
    content: str,
    checkpoint: BaselineCheckpoint,
) -> None:
    for spec in checks:
        if spec.kind != "deliverable":
            continue
        suffix = Path(spec.path).suffix.lower()
        if suffix not in _AUTO_RENDER_SUFFIXES:
            continue
        if suffix == ".json" and not _is_json_container(content):
            continue
        existing = await bridge.read_file(spec.path)
        draft = draft_bytes(suffix)
        if existing and existing != draft:
            continue
        data = render_deliverable(spec.path, content, task.instruction)
        if data is None:
            continue
        await _must_write(bridge, spec.path, data, task.limits.max_write_bytes, checkpoint)


def _is_json_container(content: str) -> bool:
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, (dict, list))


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


async def _capture_limits(bridge: Bridge, checks: tuple[CheckSpec, ...]) -> TrustedLimits:
    mesh: dict[str, MeshLimits] = {}
    stability: dict[str, StabilityLimits] = {}
    for spec in checks:
        if spec.kind == "mesh":
            mesh[spec.path] = await _initial_mesh_limits(bridge, spec)
        elif spec.kind == "stability":
            stability[spec.path] = await _initial_stability_limits(bridge, spec)
    return TrustedLimits(mesh=mesh, stability=stability)


async def _initial_mesh_limits(bridge: Bridge, spec: CheckSpec) -> MeshLimits:
    raw_limits: dict[str, object] = {}
    data = await _read_json_object(bridge, spec.path)
    if data is not None:
        raw_dict = data.get("limits")
        if isinstance(raw_dict, dict):
            for key, value in raw_dict.items():
                if isinstance(key, str):
                    raw_limits[key] = value
    for key, value in spec.limits:
        raw_limits[key] = value
    try:
        return parse_mesh_limits(raw_limits) if raw_limits else MeshLimits()
    except ValueError:
        return MeshLimits()


async def _initial_stability_limits(bridge: Bridge, spec: CheckSpec) -> StabilityLimits:
    base = StabilityLimits()
    data = await _read_json_object(bridge, spec.path)
    if data is not None:
        try:
            base = parse_stability_limits(data)
        except ValueError:
            base = StabilityLimits()
    overrides = dict(spec.limits)
    if "cfl_limit" in overrides:
        return StabilityLimits(cfl_limit=overrides["cfl_limit"], require_cfl=True)
    return base


async def _read_json_object(bridge: Bridge, path: str) -> dict[str, object] | None:
    raw = await bridge.read_file(path)
    if raw is None:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


async def _finish_gate(
    bridge: Bridge,
    checks: tuple[CheckSpec, ...],
    trusted: TrustedLimits,
    summary: str,
) -> tuple[bool, str]:
    passed, stdout = await _run_gate(bridge, checks, trusted)
    await bridge.log(f"diagnostics gate ok={passed}")
    if passed:
        return True, _passed_message(summary, checks, stdout)
    return False, _refused_message(stdout)


async def _run_gate(
    bridge: Bridge,
    checks: tuple[CheckSpec, ...],
    trusted: TrustedLimits,
) -> tuple[bool, str]:
    if not checks:
        report = Report.from_findings((Finding("checks", False, "no checks configured"),))
        return report.ok, json.dumps(report.to_json())
    findings: list[Finding] = []
    for spec in checks:
        findings.extend((await _evaluate_check(bridge, spec, trusted)).findings)
    if not any(spec.kind == "deliverable" for spec in checks):
        findings.append(Finding("deliverable", False, "at least one non-draft deliverable is required"))
    report = Report.from_findings(findings)
    return report.ok, json.dumps(report.to_json())


async def _evaluate_check(bridge: Bridge, spec: CheckSpec, trusted: TrustedLimits) -> Report:
    raw = await bridge.read_file(spec.path)
    if raw is None:
        report = Report.from_findings((Finding("open", False, "file is missing"),))
    elif spec.kind == "deliverable":
        report = _deliverable_report(spec.path, raw)
    else:
        try:
            payload = _decode_json(spec.path, raw)
        except ValueError as exc:
            report = Report.from_findings((Finding("spec", False, str(exc)),))
        else:
            if spec.kind == "units":
                report = check_units_data(payload)
            elif spec.kind == "mesh":
                report = check_mesh_data(payload, limits=trusted.mesh.get(spec.path, MeshLimits()))
            else:
                report = check_stability_data(payload, limits=trusted.stability.get(spec.path, StabilityLimits()))
    return _prefix(spec.kind, spec.path, report)


def _deliverable_report(path: str, raw: bytes) -> Report:
    suffix = Path(path).suffix.lower()
    if len(raw) >= PROTOCOL_READ_LIMIT and (_capped_magic(suffix, raw) or _capped_text(suffix, raw)):
        return Report.from_findings((Finding("open", True, "read_file capped the file"),))
    if suffix == ".xlsx":
        draft = draft_bytes(suffix)
        if draft is not None and raw == draft:
            return check_deliverable_bytes(suffix, raw)
        return _from_verification(verify_bytes("xlsx", raw))
    return check_deliverable_bytes(suffix, raw)


def _capped_text(suffix: str, raw: bytes) -> bool:
    if suffix not in {".json", ".csv", ".md", ".txt"}:
        return False
    try:
        text = _decode_capped(raw).strip()
    except UnicodeError:
        return False
    if not text:
        return False
    return not _capped_draft(suffix, text)


def _capped_draft(suffix: str, text: str) -> bool:
    if suffix in {".md", ".txt"}:
        return text.lstrip("#").strip().lower() == "draft pending diagnostic review."
    if suffix == ".json":
        return text == '{"status":"draft"}'
    if suffix == ".csv":
        return text.replace(" ", "") in {"item,value\npending,0", "item,value\r\npending,0"}
    return False


def _decode_capped(raw: bytes) -> str:
    end = len(raw)
    while end > 0 and raw[end - 1] & 0xC0 == 0x80:
        end -= 1
    if end > 0 and raw[end - 1] >= 0xC0:
        end -= 1
    return raw[:end].decode("utf-8")


def _capped_magic(suffix: str, raw: bytes) -> bool:
    if suffix in {".xlsx", ".docx", ".pptx"}:
        return raw.startswith(b"PK\x03\x04")
    if suffix == ".pdf":
        return raw.startswith(b"%PDF-")
    if suffix == ".ifc":
        return raw.startswith(b"ISO-10303-21")
    return False


def _from_verification(result: Verification) -> Report:
    return Report.from_findings((Finding("open", result.ok, result.detail),))


def _decode_json(path: str, raw: bytes) -> object:
    name = Path(path).name or path
    try:
        text = raw.decode("utf-8")
    except UnicodeError as exc:
        msg = f"cannot read {name}: {exc}"
        raise ValueError(msg) from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        msg = f"invalid JSON in {name}: {exc.msg}"
        raise ValueError(msg) from exc


def _prefix(kind: CheckKind, path: str, report: Report) -> Report:
    return Report.from_findings(
        tuple(Finding(f"{kind}:{path}:{item.name}", item.ok, item.detail) for item in report.findings)
    )


def _passed_message(summary: str, checks: tuple[CheckSpec, ...], stdout: str) -> str:
    has_engineering_checks = any(spec.kind != "deliverable" for spec in checks)
    header = (
        "Diagnostics passed. Deliverable checks verify format only."
        if has_engineering_checks
        else "Deliverable format checks passed (content not verified)."
    )
    lines = [
        header,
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
    trusted: TrustedLimits,
    call: ToolCall,
    *,
    input_paths: frozenset[str],
    checkpoint: BaselineCheckpoint,
    catalogue: CatalogueSnapshot,
    pinned: set[str],
    client: McpClient,
    clock: Clock,
) -> tuple[str, tuple[CheckSpec, ...]]:
    kind = _TOOL_KINDS.get(call.name)
    if kind is not None:
        return await _run_check_tool(bridge, checks, trusted, call, kind, input_paths=input_paths, workdir=task.workdir)
    text = await _plain_tool(bridge, task, call, checkpoint, catalogue, pinned=pinned, client=client, clock=clock)
    return text, checks


async def _plain_tool(
    bridge: Bridge,
    task: TaskMessage,
    call: ToolCall,
    checkpoint: BaselineCheckpoint,
    catalogue: CatalogueSnapshot,
    *,
    pinned: set[str],
    client: McpClient,
    clock: Clock,
) -> str:
    if call.name == "write_file":
        return await _write_tool(bridge, task, call, checkpoint)
    if call.name == "read_file":
        return await _read_tool(bridge, task, call)
    if call.name == "exec":
        return await _exec_tool(bridge, task, call, checkpoint, clock)
    if call.name == SEARCH_NAME:
        query, offset = _search_args(call)
        text = search_hits(catalogue.tools, query, offset=offset)
        _pin_search(text, pinned)
        return text
    listed = _mcp_tool(catalogue, call.name)
    if listed is not None:
        pinned.add(public_names(catalogue.tools)[id(listed)])
        return await call_tool(bridge, listed, _object_args(call), client)
    return f"unknown tool {call.name}"


async def _run_check_tool(
    bridge: Bridge,
    checks: tuple[CheckSpec, ...],
    trusted: TrustedLimits,
    call: ToolCall,
    kind: CheckKind,
    *,
    input_paths: frozenset[str],
    workdir: str,
) -> tuple[str, tuple[CheckSpec, ...]]:
    path = _object_args(call).get("path")
    if not isinstance(path, str):
        return f"{call.name} needs a path", checks
    rel = normalize_path(path, workdir)
    if not rel:
        return f"{call.name} needs a path inside the workdir", checks
    if (
        kind == "deliverable"
        and rel in input_paths
        and not any(spec.kind == "deliverable" and spec.path == rel for spec in checks)
    ):
        return f"{rel} is a supplied input file, not a requested deliverable", checks
    checks = with_check(checks, kind, rel, workdir)
    report = await _evaluate_check(bridge, CheckSpec(kind, rel), trusted)
    return _finding_lines(json.dumps(report.to_json())), checks


def _search_args(call: ToolCall) -> tuple[str, int]:
    args = _object_args(call)
    query = args.get("query")
    offset = args.get("offset")
    text = query if isinstance(query, str) else ""
    start = offset if isinstance(offset, int) and offset >= 0 else 0
    return text, start


def _pin_search(text: str, pinned: set[str]) -> None:
    if text.startswith("No keyword match"):
        return
    for name in re.findall(r"\bpublic=([A-Za-z0-9_]{1,64})\b", text):
        pinned.add(name)


def _mcp_tool(catalogue: CatalogueSnapshot, call_name: str) -> CatalogueTool | None:
    names = public_names(catalogue.tools)
    for tool in catalogue.tools:
        if names[id(tool)] == call_name:
            return tool
    return None


async def _write_tool(bridge: Bridge, task: TaskMessage, call: ToolCall, checkpoint: BaselineCheckpoint) -> str:
    args = _object_args(call)
    path = args.get("path")
    content = args.get("content")
    if not isinstance(path, str) or not isinstance(content, str):
        return "write_file needs path and content"
    rel = normalize_path(path, task.workdir)
    if not rel:
        return "write_file needs a path inside the workdir"
    try:
        await _must_write(bridge, rel, content.encode(), task.limits.max_write_bytes, checkpoint)
    except RuntimeError as exc:
        return str(exc)
    return f"wrote {rel}"


async def _read_tool(bridge: Bridge, task: TaskMessage, call: ToolCall) -> str:
    path = _object_args(call).get("path")
    if not isinstance(path, str):
        return "read_file needs a path"
    rel = normalize_path(path, task.workdir)
    if not rel:
        return "read_file needs a path inside the workdir"
    data = await bridge.read_file(rel)
    if data is None:
        return "missing"
    text = data.decode("utf-8", errors="replace")
    if len(text) > _READ_CAP:
        return text[:_READ_CAP] + "\ntruncated"
    return text


def _command_timeout(clock: Clock, task: TaskMessage) -> int | None:
    cap = task.limits.exec_timeout_sec
    left = clock.remaining()
    if left is None:
        return cap
    usable = int(left - _STOP_MARGIN_SEC)
    if usable < 1:
        return None
    return min(cap, usable)


async def _exec_tool(
    bridge: Bridge,
    task: TaskMessage,
    call: ToolCall,
    checkpoint: BaselineCheckpoint,
    clock: Clock,
) -> str:
    command = _object_args(call).get("command")
    if not isinstance(command, str) or not command.strip():
        return "exec needs a command"
    timeout = _command_timeout(clock, task)
    if timeout is None:
        return "Time left is below the stop margin."
    result = await bridge.exec(task_shell(command), timeout_sec=timeout)
    missing = missing_solver_module(result.output)
    if (
        result.exit_code != 0
        and missing
        and not _forbidden(task.instruction, missing)
        and await stage_named_packages(bridge, task, clock, (missing,))
    ):
        timeout = _command_timeout(clock, task)
        if timeout is None:
            return "Time left is below the stop margin."
        result = await bridge.exec(task_shell(command), timeout_sec=timeout)
    if not cancelled(clock):
        await capture_existing(bridge, checkpoint)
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
