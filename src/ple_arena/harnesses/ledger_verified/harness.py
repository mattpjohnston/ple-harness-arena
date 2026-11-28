from __future__ import annotations

import base64
import binascii
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ple_arena.harnesses.ledger_verified.verify import (
    Failure,
    Obligations,
    Report,
    Sealed,
    advance,
    draft_text,
    objective_of,
    parse_obligations,
    verify_draft,
)
from ple_arena.interface import Bridge, Clock, ModelClient, Outcome, TaskMessage, ToolCall

MODEL_TURN_CAP = 3
_STOP_REMAINING_SEC = 30.0
_FORWARDED_TOOL_RESULT_BYTES = 8000
_WHEELS = "/tmp/.wheels"
_WRITE_DESCRIPTION = "Write a deliverable. content is text. content_base64 is pdf, xlsx, docx, or ifc."
_EXEC_DESCRIPTION = "Run a workdir command. A short stdout prefix is sent only on a later model turn."

FORWARDED_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": _WRITE_DESCRIPTION,
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "content_base64": {"type": "string"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "exec",
            "description": _EXEC_DESCRIPTION,
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "Stop after the local checks pass.",
            "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        },
    },
]


def catalogue_bytes() -> int:
    return len(json.dumps(FORWARDED_TOOLS, separators=(",", ":")).encode("utf-8"))


@dataclass
class _Ledger:
    sealed: Sealed | None = None
    turns: int = 0
    passes: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    tool_bytes: int = 0
    correction: str = ""
    pending: str = ""
    stop: bool = False


@dataclass(frozen=True)
class _World:
    task: TaskMessage
    bridge: Bridge
    model: ModelClient
    clock: Clock
    obligations: Obligations
    deadline: float


class LedgerVerifiedHarness:
    name = "ledger_verified"

    def __init__(self, wheel_source: Path | None = None) -> None:
        if wheel_source is None:
            self._wheel_source = Path(__file__).resolve().parent / "wheels"
        else:
            self._wheel_source = wheel_source

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        obligations = parse_obligations(task.instruction, task.workdir)
        await _stage_wheels(bridge, self._wheel_source)
        await _seed(bridge, obligations)
        await bridge.log(_obligation_line(obligations))
        ledger = _Ledger()
        world = _World(task, bridge, model, clock, obligations, _deadline(task))
        await _model_turns(ledger, world)
        if ledger.turns == 0:
            await _verify_disk(ledger, world)
        cost = _cost_line(
            turns=ledger.turns,
            passes=ledger.passes,
            tool_bytes=ledger.tool_bytes,
            input_tokens=ledger.input_tokens,
            output_tokens=ledger.output_tokens,
        )
        await bridge.log(cost)
        message, error = _finish_message(obligations, ledger.sealed, ledger.correction, cost)
        return Outcome(final_message=message, error=error)


def _time_short(clock: Clock) -> bool:
    remaining = clock.remaining()
    return remaining is not None and remaining < _STOP_REMAINING_SEC


async def _model_turns(ledger: _Ledger, world: _World) -> None:
    for _ in range(MODEL_TURN_CAP):
        if _time_short(world.clock):
            return
        await _one_model_turn(ledger, world)
        if ledger.stop:
            return


async def _one_model_turn(ledger: _Ledger, world: _World) -> None:
    attachment = f"\n{ledger.pending}" if ledger.pending else ""
    reply = await world.model.complete(
        _messages(world.task.instruction, ledger.sealed, attachment), tools=FORWARDED_TOOLS
    )
    ledger.turns += 1
    ledger.tool_bytes += catalogue_bytes() + len(attachment.encode("utf-8"))
    ledger.input_tokens += reply.input_tokens
    ledger.output_tokens += reply.output_tokens
    await world.bridge.usage(reply.model, reply.input_tokens, reply.output_tokens, reply.cache_read_tokens)
    ledger.pending, finished = await _apply(world.task, world.bridge, reply.tool_calls)
    files = await _read_files(world.bridge, world.obligations)
    report = verify_draft(files, world.obligations)
    ledger.passes += report.passes
    objective = objective_of(draft_text(files))
    if report.failures or objective is None:
        await _reject_draft(ledger, world, report, objective)
        return
    await _accept_draft(ledger, world, objective, files, finished=finished)


async def _reject_draft(ledger: _Ledger, world: _World, report: Report, objective: float | None) -> None:
    ledger.correction = _correction(report, objective, world.obligations)
    if ledger.correction:
        await world.bridge.log(ledger.correction)
    if ledger.sealed is not None:
        await _restore(world.bridge, ledger.sealed)
    ledger.stop = True


async def _accept_draft(
    ledger: _Ledger,
    world: _World,
    objective: float,
    files: dict[str, bytes | None],
    *,
    finished: bool,
) -> None:
    previous = ledger.sealed
    ledger.sealed, label = advance(previous, objective=objective, files=_present(files))
    await _log_checkpoint(world.bridge, label, objective, world.clock.elapsed(), world.deadline)
    if label == "reject" and previous is not None:
        await _restore(world.bridge, previous)
        ledger.sealed = previous
    if finished:
        ledger.stop = True


async def _verify_disk(ledger: _Ledger, world: _World) -> None:
    files = await _read_files(world.bridge, world.obligations)
    report = verify_draft(files, world.obligations)
    ledger.passes += report.passes
    objective = objective_of(draft_text(files))
    if report.failures or objective is None:
        ledger.correction = _correction(report, objective, world.obligations)
        if ledger.correction:
            await world.bridge.log(ledger.correction)
        return
    ledger.sealed, _label = advance(None, objective=objective, files=_present(files))
    await _log_checkpoint(world.bridge, "seal", objective, world.clock.elapsed(), world.deadline)
    ledger.correction = ""


def _messages(instruction: str, sealed: Sealed | None, attachment: str) -> list[dict[str, Any]]:
    status = "unsealed" if sealed is None else f"sealed objective={sealed.objective:g}"
    system = (
        "Write every deliverable. A labeled quantity must use the same dimension as the instruction. "
        "Put equation: <numeric expr> on its own line and make that expr evaluate to 0. "
        "Put a CSV header for each code column and keep every value inside the bounds. "
        "Put objective: <number> on its own line. "
        "A draft is sealed only when every local check passes. "
        "A later draft is kept only when its objective is strictly higher."
    )
    user = f"{instruction.rstrip()}\n{status}{attachment}"
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _cost_line(*, turns: int, passes: int, tool_bytes: int, input_tokens: int, output_tokens: int) -> str:
    ratio = 0.0 if turns == 0 else passes / turns
    return (
        f"cost model_turns={turns} model_turn_cap={MODEL_TURN_CAP} "
        f"verifier_passes={passes} verifier_per_turn={ratio:.3f} "
        f"tool_bytes={tool_bytes} input_tokens={input_tokens} output_tokens={output_tokens}"
    )


def _finish_message(
    obligations: Obligations, sealed: Sealed | None, correction: str, cost: str
) -> tuple[str, str | None]:
    if sealed is not None:
        paths = ", ".join(obligations.files)
        body = f"Deliverables: {paths}. Best objective: {sealed.objective:g}."
        return f"{body}\n{cost}", None
    return f"{correction or 'gate failed'}\n{cost}", "gate failed; refused done"


def _correction(report: Report, objective: float | None, obligations: Obligations) -> str:
    failures = list(report.failures)
    if not failures and objective is None:
        path = obligations.files[0] if obligations.files else "-"
        failures.append(Failure("objective", path, "objective missing"))
    return "\n".join(f"correction check={item.check} path={item.path} detail={item.detail}" for item in failures)


def _obligation_line(obligations: Obligations) -> str:
    residual = 1 if obligations.residual else 0
    return (
        f"obligations files={len(obligations.files)} units={len(obligations.units)} "
        f"residual={residual} codes={len(obligations.codes)}"
    )


def _deadline(task: TaskMessage) -> float:
    timeout = task.limits.agent_timeout_sec
    if timeout is None:
        return math.inf
    return 0.25 * float(timeout)


async def _log_checkpoint(bridge: Bridge, label: str, objective: float, elapsed: float, deadline: float) -> None:
    if label == "seal":
        mark = "untimed" if math.isinf(deadline) else str(int(deadline))
        late = " late" if elapsed > deadline else ""
        await bridge.log(f"sealed objective={objective:g} seal_by={mark} elapsed={elapsed:g}{late}")
        return
    if label == "keep":
        await bridge.log(f"checkpoint keep objective={objective:g}")
        return
    await bridge.log(f"checkpoint reject objective={objective:g}")


def _wheel_payloads(source: Path) -> tuple[tuple[str, bytes], ...]:
    if not source.is_dir():
        return ()
    rows: list[tuple[str, bytes]] = []
    for wheel in sorted(source.glob("*.whl")):
        if wheel.is_file():
            rows.append((f"{_WHEELS}/{wheel.name}", wheel.read_bytes()))
    return tuple(rows)


async def _stage_wheels(bridge: Bridge, source: Path) -> None:
    for path, data in _wheel_payloads(source):
        await _put(bridge, path, data)


async def _seed(bridge: Bridge, obligations: Obligations) -> None:
    for path in obligations.files:
        if await bridge.read_file(path) is None:
            await _put(bridge, path, _placeholder(path))


def _placeholder(path: str) -> bytes:
    suffix = Path(path).suffix.lower()
    if suffix == ".pdf":
        return b"%PDF-1.4\n"
    if suffix == ".json":
        return b"{}\n"
    if suffix == ".csv":
        return b"column\n"
    if suffix == ".ifc":
        return b"ISO-10303-21;\n"
    if suffix in {".xlsx", ".docx"}:
        return b""
    return b"# draft\n"


async def _put(bridge: Bridge, path: str, content: bytes) -> None:
    current = await bridge.read_file(path)
    if current == content:
        return
    await bridge.write_file(path, content)


async def _restore(bridge: Bridge, sealed: Sealed) -> None:
    for path, content in sealed.files:
        await _put(bridge, path, content)


async def _read_files(bridge: Bridge, obligations: Obligations) -> dict[str, bytes | None]:
    files: dict[str, bytes | None] = {}
    for path in obligations.files:
        files[path] = await bridge.read_file(path)
    return files


def _present(files: dict[str, bytes | None]) -> tuple[tuple[str, bytes], ...]:
    return tuple((path, data) for path, data in files.items() if data is not None)


async def _apply(task: TaskMessage, bridge: Bridge, calls: tuple[ToolCall, ...]) -> tuple[str, bool]:
    chunks: list[str] = []
    finished = False
    for call in calls:
        args = _arguments(call.arguments)
        if call.name == "write_file":
            await _write(task, bridge, args)
        elif call.name == "exec":
            command = args.get("command")
            if isinstance(command, str) and command.strip():
                result = await bridge.exec(command)
                chunks.append(f"exec_exit={result.exit_code}\n{result.output}")
        elif call.name == "finish":
            finished = True
    blob = "\n".join(chunks).encode("utf-8")[:_FORWARDED_TOOL_RESULT_BYTES].decode("utf-8", errors="ignore")
    return blob, finished


async def _write(task: TaskMessage, bridge: Bridge, args: dict[str, Any]) -> None:
    path = args.get("path")
    if not isinstance(path, str):
        return
    resolved = _resolve_write(path, task.workdir)
    if resolved is None:
        return
    data = _content_bytes(args)
    if data is None:
        return
    await _put(bridge, resolved, data)


def _content_bytes(args: dict[str, Any]) -> bytes | None:
    encoded = args.get("content_base64")
    if isinstance(encoded, str):
        try:
            return base64.b64decode(encoded, validate=True)
        except binascii.Error:
            return None
    content = args.get("content")
    if isinstance(content, str):
        return content.encode("utf-8")
    return None


def _resolve_write(path: str, workdir: str) -> str | None:
    raw = path.replace("\\", "/")
    root = workdir.rstrip("/") or "/"
    if not raw.startswith("/"):
        raw = f"{root}/{raw}"
    parts: list[str] = []
    for piece in raw.split("/"):
        if piece in ("", "."):
            continue
        if piece == "..":
            if not parts:
                return None
            parts.pop()
            continue
        parts.append(piece)
    full = "/" + "/".join(parts)
    if full == root or full.startswith(f"{root}/"):
        return full
    return None


def _arguments(raw: str) -> dict[str, Any]:
    try:
        loaded = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {}
    if isinstance(loaded, dict):
        return loaded
    return {}
