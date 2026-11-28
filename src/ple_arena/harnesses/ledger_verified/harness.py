from __future__ import annotations

import base64
import binascii
import contextlib
import json
import math
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ple_arena.harnesses.ledger_verified.verify import (
    Obligations,
    Report,
    Sealed,
    advance,
    parse_obligations,
    verify_draft,
)
from ple_arena.interface import Bridge, Clock, ModelClient, Outcome, TaskMessage, ToolCall

MODEL_TURN_CAP = 3
_STOP_REMAINING_SEC = 30.0
_FORWARDED_TOOL_RESULT_BYTES = 8000
_WHEEL_CAP = 32 * 1024 * 1024
_WHEELS = "/tmp/.wheels"
_WRITE_DESCRIPTION = "Write a deliverable. content is text. content_base64 is pdf, xlsx, docx, pptx, or ifc."
_EXEC_DESCRIPTION = "Run a workdir command. A short stdout prefix is sent only on a later model turn."
_RESTORE_ERROR = "restore failed; refused done"
_GATE_ERROR = "gate failed; refused done"
_WRITE_ERRORS = (OSError, ValueError, RuntimeError, UnicodeError)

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
    disk_error: str = ""


@dataclass(frozen=True)
class _World:
    task: TaskMessage
    bridge: Bridge
    model: ModelClient
    clock: Clock
    obligations: Obligations
    deadline: float
    write_limit: int


class LedgerVerifiedHarness:
    name = "ledger_verified"

    def __init__(self, wheel_source: Path | None = None) -> None:
        if wheel_source is None:
            self._wheel_source = Path(__file__).resolve().parent / "wheels"
        else:
            self._wheel_source = wheel_source

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        ledger = _Ledger()
        try:
            return await self._run(task, bridge, model, clock, ledger)
        except Exception as exc:
            return await _aborted(bridge, ledger, exc)

    async def _run(
        self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock, ledger: _Ledger
    ) -> Outcome:
        obligations = parse_obligations(task.instruction, task.workdir)
        limit = task.limits.max_write_bytes
        staged = await _stage_wheels(bridge, self._wheel_source, limit, task.workdir)
        await _seed(bridge, obligations, limit, task.workdir)
        await bridge.log(_obligation_line(obligations))
        if not staged:
            ledger.disk_error = _RESTORE_ERROR
        world = _World(task, bridge, model, clock, obligations, _deadline(task), limit)
        await _model_turns(ledger, world)
        if ledger.turns == 0 and not ledger.disk_error:
            await _verify_disk(ledger, world)
        cost = _cost_line(
            turns=ledger.turns,
            passes=ledger.passes,
            tool_bytes=ledger.tool_bytes,
            input_tokens=ledger.input_tokens,
            output_tokens=ledger.output_tokens,
        )
        await bridge.log(cost)
        message, error = _finish_message(obligations, ledger, cost)
        return Outcome(final_message=message, error=error)


def _time_short(clock: Clock) -> bool:
    remaining = clock.remaining()
    return remaining is not None and remaining < _STOP_REMAINING_SEC


async def _model_turns(ledger: _Ledger, world: _World) -> None:
    for _ in range(MODEL_TURN_CAP):
        if ledger.stop or _time_short(world.clock):
            return
        await _one_model_turn(ledger, world)


async def _one_model_turn(ledger: _Ledger, world: _World) -> None:
    before = await _read_files(world.bridge, world.obligations)
    attachment = f"\n{ledger.pending}" if ledger.pending else ""
    reply = await world.model.complete(
        _messages(world.task.instruction, ledger.sealed, ledger.correction, attachment),
        tools=FORWARDED_TOOLS,
    )
    ledger.turns += 1
    ledger.tool_bytes += catalogue_bytes() + len(attachment.encode("utf-8"))
    ledger.input_tokens += reply.input_tokens
    ledger.output_tokens += reply.output_tokens
    await world.bridge.usage(reply.model, reply.input_tokens, reply.output_tokens, reply.cache_read_tokens)
    ledger.pending, finished = await _apply(world, reply.tool_calls)
    files = await _read_files(world.bridge, world.obligations)
    report = verify_draft(files, world.obligations)
    ledger.passes += report.passes
    if report.failures:
        await _reject_draft(ledger, world, report, before)
        return
    ledger.correction = ""
    await _accept_draft(ledger, world, report.objective, files, before, finished=finished)


async def _reject_draft(ledger: _Ledger, world: _World, report: Report, before: dict[str, bytes | None]) -> None:
    ledger.correction = _correction(report)
    if ledger.correction:
        await world.bridge.log(ledger.correction)
    if not await _restore_map(world.bridge, before, world.write_limit, world.task.workdir):
        _mark_disk(ledger)


async def _accept_draft(
    ledger: _Ledger,
    world: _World,
    objective: float | None,
    files: dict[str, bytes | None],
    before: dict[str, bytes | None],
    *,
    finished: bool,
) -> None:
    previous = ledger.sealed
    ledger.sealed, label = advance(previous, objective=objective, files=_present(files))
    await _log_checkpoint(world.bridge, label, objective, world.clock.elapsed(), world.deadline)
    if label == "reject":
        ledger.sealed = previous
        if not await _restore_map(world.bridge, before, world.write_limit, world.task.workdir):
            _mark_disk(ledger)
            return
    if finished:
        ledger.stop = True


async def _verify_disk(ledger: _Ledger, world: _World) -> None:
    files = await _read_files(world.bridge, world.obligations)
    report = verify_draft(files, world.obligations)
    ledger.passes += report.passes
    if report.failures:
        ledger.correction = _correction(report)
        if ledger.correction:
            await world.bridge.log(ledger.correction)
        return
    ledger.sealed, _label = advance(None, objective=report.objective, files=_present(files))
    await _log_checkpoint(world.bridge, "seal", report.objective, world.clock.elapsed(), world.deadline)
    ledger.correction = ""


def _mark_disk(ledger: _Ledger) -> None:
    ledger.disk_error = _RESTORE_ERROR
    ledger.stop = True


async def _aborted(bridge: Bridge, ledger: _Ledger, exc: Exception) -> Outcome:
    cost = _cost_line(
        turns=ledger.turns,
        passes=ledger.passes,
        tool_bytes=ledger.tool_bytes,
        input_tokens=ledger.input_tokens,
        output_tokens=ledger.output_tokens,
    )
    with contextlib.suppress(Exception):
        await bridge.log(cost)
    name = type(exc).__name__
    return Outcome(final_message=f"harness error: {name}\n{cost}", error=f"harness error: {name}")


def _messages(instruction: str, sealed: Sealed | None, correction: str, attachment: str) -> list[dict[str, Any]]:
    status = "unsealed" if sealed is None else f"sealed objective={_show(sealed.objective)}"
    note = f"\n{correction}" if correction else ""
    system = (
        "Write every deliverable. A labeled quantity must use the same dimension as the instruction. "
        "Put equation: <expr> on its own line. The expr must be numeric and evaluate to 0. "
        "Put a CSV header for each code column and keep every value inside the bounds. "
        "Put objective: <number> on its own line when you have a score. "
        "A draft is sealed only when every local check passes. "
        "A failed check is returned as a correction. Fix that check and write the file again. "
        "A later draft is kept only when its objective is strictly higher."
    )
    user = f"{instruction.rstrip()}\n{status}{note}{attachment}"
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _cost_line(*, turns: int, passes: int, tool_bytes: int, input_tokens: int, output_tokens: int) -> str:
    ratio = 0.0 if turns == 0 else passes / turns
    return (
        f"cost model_turns={turns} model_turn_cap={MODEL_TURN_CAP} "
        f"verifier_passes={passes} verifier_per_turn={ratio:.3f} "
        f"tool_bytes={tool_bytes} input_tokens={input_tokens} output_tokens={output_tokens}"
    )


def _finish_message(obligations: Obligations, ledger: _Ledger, cost: str) -> tuple[str, str | None]:
    if ledger.disk_error:
        body = ledger.disk_error if not ledger.correction else f"{ledger.correction}\n{ledger.disk_error}"
        return f"{body}\n{cost}", ledger.disk_error
    if ledger.sealed is not None:
        paths = ", ".join(obligations.files)
        body = f"Deliverables: {paths}. Best objective: {_show(ledger.sealed.objective)}."
        return f"{body}\n{cost}", None
    return f"{ledger.correction or 'gate failed'}\n{cost}", _GATE_ERROR


def _correction(report: Report) -> str:
    return "\n".join(f"correction check={item.check} path={item.path} detail={item.detail}" for item in report.failures)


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


def _show(objective: float | None) -> str:
    if objective is None:
        return "none"
    return f"{objective:g}"


async def _log_checkpoint(bridge: Bridge, label: str, objective: float | None, elapsed: float, deadline: float) -> None:
    shown = _show(objective)
    if label == "seal":
        mark = "untimed" if math.isinf(deadline) else str(int(deadline))
        late = " late" if elapsed > deadline else ""
        await bridge.log(f"sealed objective={shown} seal_by={mark} elapsed={elapsed:g}{late}")
        return
    if label == "keep":
        await bridge.log(f"checkpoint keep objective={shown}")
        return
    await bridge.log(f"checkpoint reject objective={shown}")


def _wheel_payloads(source: Path) -> tuple[tuple[str, bytes], ...]:
    if not source.is_dir():
        return ()
    rows: list[tuple[str, bytes]] = []
    for wheel in sorted(source.glob("*.whl")):
        data = _wheel_bytes(wheel)
        if data is not None:
            rows.append((f"{_WHEELS}/{wheel.name}", data))
    return tuple(rows)


def _wheel_bytes(wheel: Path) -> bytes | None:
    try:
        info = wheel.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    if info.st_size > _WHEEL_CAP:
        return None
    try:
        data = wheel.read_bytes()
    except OSError:
        return None
    if len(data) != info.st_size or len(data) > _WHEEL_CAP:
        return None
    return data


async def _stage_wheels(bridge: Bridge, source: Path, limit: int, logical: str) -> bool:
    ok = True
    for path, data in _wheel_payloads(source):
        if _dest_is_symlink(bridge, path, logical):
            continue
        if not await _put(bridge, path, data, limit=limit, logical=logical):
            ok = False
    return ok


async def _seed(bridge: Bridge, obligations: Obligations, limit: int, logical: str) -> None:
    for path in obligations.files:
        try:
            current = await bridge.read_file(path)
        except _WRITE_ERRORS:
            current = None
        if current is None:
            await _put(bridge, path, _placeholder(path), limit=limit, logical=logical)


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
    if suffix in {".xlsx", ".docx", ".pptx"}:
        return b""
    return b"# draft\n"


async def _put(bridge: Bridge, path: str, content: bytes, *, limit: int, logical: str | None = None) -> bool:
    if "\x00" in path or _dest_is_symlink(bridge, path, logical):
        return False
    try:
        current = await bridge.read_file(path)
        if current == content:
            return True
        return await _send(bridge, path, content, limit)
    except _WRITE_ERRORS:
        return False


async def _send(bridge: Bridge, path: str, content: bytes, limit: int) -> bool:
    if limit < 1 and content:
        return False
    size = max(limit, 0)
    pieces = (
        [content] if len(content) <= size else [content[index : index + size] for index in range(0, len(content), size)]
    )
    for index, piece in enumerate(pieces):
        if not await bridge.write_file(path, piece, append=index > 0):
            return False
    written = await bridge.read_file(path)
    return written == content


async def _restore_map(bridge: Bridge, files: dict[str, bytes | None], limit: int, logical: str) -> bool:
    ok = True
    for path, data in files.items():
        if data is None:
            continue
        if not await _put(bridge, path, data, limit=limit, logical=logical):
            ok = False
    return ok


async def _read_files(bridge: Bridge, obligations: Obligations) -> dict[str, bytes | None]:
    files: dict[str, bytes | None] = {}
    for path in obligations.files:
        try:
            files[path] = await bridge.read_file(path)
        except _WRITE_ERRORS:
            files[path] = None
    return files


def _present(files: dict[str, bytes | None]) -> tuple[tuple[str, bytes], ...]:
    return tuple((path, data) for path, data in files.items() if data is not None)


async def _apply(world: _World, calls: tuple[ToolCall, ...]) -> tuple[str, bool]:
    chunks: list[str] = []
    finished = False
    for call in calls:
        args = _arguments(call.arguments)
        if call.name == "write_file":
            await _write(world, args)
        elif call.name == "exec":
            command = args.get("command")
            if isinstance(command, str):
                await _exec(world, command, chunks)
        elif call.name == "finish":
            finished = True
    blob = "\n".join(chunks).encode("utf-8")[:_FORWARDED_TOOL_RESULT_BYTES].decode("utf-8", errors="ignore")
    return blob, finished


async def _exec(world: _World, command: str, chunks: list[str]) -> None:
    safe = _safe_command(command)
    if safe is None:
        chunks.append("exec_rejected")
        return
    try:
        result = await world.bridge.exec(safe)
    except _WRITE_ERRORS:
        chunks.append("exec_rejected")
        return
    chunks.append(f"exec_exit={result.exit_code}\n{result.output}")


def _safe_command(command: str) -> str | None:
    if "\x00" in command or not command.strip():
        return None
    try:
        command.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return command


def _dest_is_symlink(bridge: Bridge, path: str, logical: str | None = None) -> bool:
    mapped = _mapped_dest(bridge, path, logical)
    if mapped is None:
        return _host_redirects(path)
    leaf, root = mapped
    return _chain_redirects(leaf, root)


def _host_redirects(path: str) -> bool:
    raw = path.replace("\\", "/")
    if not raw.startswith("/"):
        return False
    cursor = Path("/")
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return True
        cursor = cursor / part
        try:
            if cursor.is_symlink():
                return True
        except OSError:
            return True
        if not cursor.exists():
            break
    return False


def _bridge_root(bridge: Bridge) -> Path | None:
    named = _named_root(bridge)
    if named is not None:
        return named
    for value in _attr_values(bridge):
        if isinstance(value, Path) and value.is_dir():
            return value
    for value in _attr_values(bridge):
        nested = _named_root(value)
        if nested is not None:
            return nested
    return _string_storage(bridge)


def _string_storage(bridge: Bridge) -> Path | None:
    values: list[object] = [bridge]
    values.extend(_attr_values(bridge))
    for value in values:
        for name in ("storage", "store", "root", "scratch", "directory", "folder", "base"):
            raw = getattr(value, name, None)
            if not isinstance(raw, str) or not raw.startswith("/"):
                continue
            candidate = Path(raw)
            if candidate.is_dir():
                return candidate
    return None


def _named_root(obj: object) -> Path | None:
    for name in ("workdir", "root", "scratch", "directory", "folder", "base"):
        value = getattr(obj, name, None)
        if isinstance(value, Path):
            return value
    return None


def _attr_values(obj: object) -> list[object]:
    try:
        return list(vars(obj).values())
    except TypeError:
        return []


def _logical_prefix(bridge: Bridge, path: str, hint: str | None) -> str:
    task = getattr(bridge, "task", None)
    if task is not None:
        return _clean_workdir(getattr(task, "workdir", None)) or _clean_workdir(hint) or "/app"
    best = ""
    for item in _string_workdirs(bridge):
        if _prefixes(item, path) and len(item) > len(best):
            best = item
    if best:
        return best
    hinted = _clean_workdir(hint)
    if hinted and _prefixes(hinted, path):
        return hinted
    return "/app"


def _string_workdirs(bridge: Bridge) -> list[str]:
    found: list[str] = []
    values: list[object] = [bridge]
    values.extend(_attr_values(bridge))
    for value in values:
        for name in ("workdir", "logical_workdir", "task_workdir", "prefix"):
            raw = getattr(value, name, None)
            if isinstance(raw, str) and raw.startswith("/"):
                cleaned = raw.rstrip("/") or "/"
                found.append(cleaned)
    return found


def _clean_workdir(value: object) -> str | None:
    if not isinstance(value, str) or not value.startswith("/"):
        return None
    return value.rstrip("/") or "/"


def _prefixes(root: str, path: str) -> bool:
    return path == root or path.startswith(f"{root}/")


def _mapped_dest(bridge: Bridge, path: str, hint: str | None = None) -> tuple[Path, Path] | None:
    root = _bridge_root(bridge)
    if root is None:
        return None
    logical = _logical_prefix(bridge, path, hint)
    raw = path.replace("\\", "/")
    if raw == logical or raw.startswith(f"{logical}/"):
        relative = raw[len(logical) :].lstrip("/")
    elif raw.startswith("/"):
        relative = raw.lstrip("/")
    else:
        relative = raw
    parts = [part for part in relative.split("/") if part not in ("", ".")]
    return root.joinpath(*parts), root


def _chain_redirects(leaf: Path, root: Path) -> bool:
    try:
        home = root.resolve()
        parts = leaf.relative_to(root).parts
    except (OSError, ValueError):
        return True
    cursor = root
    for part in parts:
        cursor = cursor / part
        try:
            if cursor.is_symlink():
                target = cursor.resolve()
                return not target.is_relative_to(home) or target != cursor
        except OSError:
            return True
        if not cursor.exists():
            break
    return False


async def _write(world: _World, args: dict[str, Any]) -> None:
    path = args.get("path")
    if not isinstance(path, str):
        return
    resolved = _resolve_write(path, world.task.workdir)
    data = _content_bytes(args)
    if resolved is None or data is None:
        return
    await _put(world.bridge, resolved, data, limit=world.write_limit, logical=world.task.workdir)


def _content_bytes(args: dict[str, Any]) -> bytes | None:
    encoded = args.get("content_base64")
    if isinstance(encoded, str):
        try:
            return base64.b64decode(encoded.encode("ascii"), validate=True)
        except (binascii.Error, UnicodeEncodeError, ValueError):
            return None
    content = args.get("content")
    if isinstance(content, str):
        try:
            return content.encode("utf-8")
        except UnicodeEncodeError:
            return None
    return None


def _resolve_write(path: str, workdir: str) -> str | None:
    if "\x00" in path or "\x00" in workdir:
        return None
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
    if full == root:
        return None
    if full.startswith(f"{root}/"):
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
