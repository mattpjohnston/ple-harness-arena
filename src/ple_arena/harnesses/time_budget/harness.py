"""Time-budget harness.

Drafts go to disk before the first model call, so a slow reply cannot miss the
25 percent mark. The loop plans against clock.remaining(), forces one more write
of each deliverable at 70 percent, and returns an Outcome at 90 percent. A step
that finds the clock already at zero returns a summary of the files already there.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any

from ple_arena.harnesses.time_budget.drafts import (
    Deliverable,
    draft_bytes,
    match_deliverable,
    opens,
    parse_deliverables,
    task_path,
)
from ple_arena.harnesses.time_budget.transcript import (
    ToolOutput,
    Transcript,
    Turn,
    estimate_tokens,
)
from ple_arena.interface import Bridge, Clock, ModelClient, Outcome, TaskMessage, ToolCall

DRAFT_PERCENT = 25
FINAL_WRITE_PERCENT = 70
OUTCOME_PERCENT = 90
DEFAULT_TOKEN_BUDGET = 12_000
_TIME_UP = "Time ran out mid-step."
_STOPPED = "Stopped with time left so the outcome is in before the budget ends."
_FINISHED = "Finished the deliverables."
_COMPACTED = "Compacted old tool output to stay within the token budget."
_TOOL_CHARS = 8_000

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Replace a file under the task workdir. Deliverables must stay in a format that opens.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a UTF-8 file under the task workdir.",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "exec",
            "description": "Run one bash command in the task workdir.",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "note",
            "description": "Record a decision note that must survive context compaction.",
            "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "Stop once every deliverable is in place.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


class Phase(Enum):
    DRAFT = "draft"
    IMPROVE = "improve"
    FINALISE = "finalise"


_PHASE_TEXT = {
    Phase.DRAFT: "Phase draft. The rough drafts are on disk. Improve every deliverable and keep it valid.",
    Phase.IMPROVE: "Phase improve. Raise the quality of every deliverable. Keep each file valid.",
    Phase.FINALISE: "Phase final. Write the last updates to every deliverable, then call finish.",
}


@dataclass(frozen=True)
class PhasePlan:
    budget_sec: float
    draft_by_sec: float
    final_write_sec: float
    outcome_by_sec: float


@dataclass(frozen=True)
class WriteFile:
    path: str
    content: str


@dataclass(frozen=True)
class ReadFile:
    path: str


@dataclass(frozen=True)
class Exec:
    command: str


@dataclass(frozen=True)
class Note:
    text: str


@dataclass(frozen=True)
class Finish:
    pass


@dataclass(frozen=True)
class Unknown:
    name: str
    detail: str


Action = WriteFile | ReadFile | Exec | Note | Finish | Unknown


class TimeBudgetHarness:
    name = "time_budget"

    def __init__(self, token_budget: int = DEFAULT_TOKEN_BUDGET) -> None:
        if token_budget < 1:
            msg = "token_budget must be positive"
            raise ValueError(msg)
        self.token_budget = token_budget

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        deliverables = parse_deliverables(task.instruction)
        transcript = Transcript(
            instruction=task.instruction,
            deliverable_paths=tuple(item.path for item in deliverables),
            notes=await _write_drafts(bridge, task, deliverables),
            latest_instruction=_PHASE_TEXT[Phase.DRAFT],
            turns=(),
        )
        finalised = False
        while True:
            plan = phase_plan(clock, task)
            if _time_up(clock):
                return _outcome(clock, transcript, _TIME_UP)
            if _past_outcome(clock, plan):
                transcript = await _maybe_final(finalised, bridge, task, deliverables, transcript)
                return _outcome(clock, transcript, _STOPPED)
            phase = phase_for(clock.elapsed(), plan)
            if phase is Phase.FINALISE and not finalised:
                transcript = await _maybe_final(False, bridge, task, deliverables, transcript)
                finalised = True
            transcript = _compact(transcript.with_latest(_PHASE_TEXT[phase]), self.token_budget)
            reply = await model.complete(transcript.messages(), tools=TOOLS)
            await bridge.usage(reply.model, reply.input_tokens, reply.output_tokens, reply.cache_read_tokens)
            plan = phase_plan(clock, task)
            if _time_up(clock):
                return _outcome(clock, transcript, _TIME_UP)
            if _past_outcome(clock, plan):
                transcript = await _maybe_final(finalised, bridge, task, deliverables, transcript)
                return _outcome(clock, transcript, _STOPPED)
            work = tuple(call for call in reply.tool_calls if call.name != "finish")
            finish = not reply.tool_calls or any(call.name == "finish" for call in reply.tool_calls)
            if work:
                transcript, stopped = await _apply_tools(
                    transcript,
                    work,
                    bridge=bridge,
                    task=task,
                    clock=clock,
                    deliverables=deliverables,
                )
                if stopped:
                    return _outcome(clock, transcript, _TIME_UP)
            if finish:
                if clock.elapsed() >= plan.final_write_sec:
                    transcript = await _maybe_final(finalised, bridge, task, deliverables, transcript)
                return _outcome(clock, transcript, _FINISHED)


HARNESS = TimeBudgetHarness()


def phase_plan(clock: Clock, task: TaskMessage) -> PhasePlan:
    elapsed = clock.elapsed()
    remaining = clock.remaining()
    if remaining is None:
        limit = task.limits.agent_timeout_sec
        budget = float(limit if limit is not None else 21600)
    else:
        budget = max(elapsed + remaining, 1.0)
    return PhasePlan(
        budget_sec=budget,
        draft_by_sec=_mark(budget, DRAFT_PERCENT),
        final_write_sec=_mark(budget, FINAL_WRITE_PERCENT),
        outcome_by_sec=_mark(budget, OUTCOME_PERCENT),
    )


def phase_for(elapsed: float, plan: PhasePlan) -> Phase:
    if elapsed >= plan.final_write_sec:
        return Phase.FINALISE
    if elapsed >= plan.draft_by_sec:
        return Phase.IMPROVE
    return Phase.DRAFT


def parse_action(call: ToolCall) -> Action:
    raw = _load_arguments(call)
    if isinstance(raw, Unknown):
        return raw
    parser = _PARSERS.get(call.name)
    if parser is None:
        return Unknown(call.name, "unknown tool")
    return parser(raw)


def _load_arguments(call: ToolCall) -> dict[str, Any] | Unknown:
    try:
        raw = json.loads(call.arguments) if call.arguments else {}
    except json.JSONDecodeError:
        return Unknown(call.name, "arguments are not JSON")
    if not isinstance(raw, dict):
        return Unknown(call.name, "arguments are not an object")
    return raw


async def _write_drafts(bridge: Bridge, task: TaskMessage, deliverables: tuple[Deliverable, ...]) -> tuple[str, ...]:
    notes: list[str] = []
    for item in deliverables:
        path = task_path(task.workdir, item.path)
        current = await bridge.read_file(path)
        if current is not None and opens(item.suffix, current):
            notes.append(f"Kept existing {item.path}")
            continue
        wrote = await bridge.write_file(path, draft_bytes(item, task.instruction))
        notes.append(f"Drafted {item.path}" if wrote else f"Draft write failed for {item.path}")
    return tuple(notes)


async def _final_write(bridge: Bridge, task: TaskMessage, deliverables: tuple[Deliverable, ...]) -> str:
    for item in deliverables:
        path = task_path(task.workdir, item.path)
        current = await bridge.read_file(path)
        if current is None or not opens(item.suffix, current):
            current = draft_bytes(item, task.instruction)
        await bridge.write_file(path, current)
    names = ", ".join(item.path for item in deliverables) or "nothing"
    return f"Final write of {names}"


async def _maybe_final(
    finalised: bool,
    bridge: Bridge,
    task: TaskMessage,
    deliverables: tuple[Deliverable, ...],
    transcript: Transcript,
) -> Transcript:
    if finalised:
        return transcript
    note = await _final_write(bridge, task, deliverables)
    return transcript.with_notes((*transcript.notes, note))


def _compact(transcript: Transcript, token_budget: int) -> Transcript:
    if estimate_tokens(transcript.messages()) <= token_budget:
        return transcript
    compacted = transcript.compact(token_budget)
    if _COMPACTED in compacted.notes:
        return compacted.compact(token_budget)
    return compacted.with_notes((*compacted.notes, _COMPACTED)).compact(token_budget)


def _outcome(clock: Clock, transcript: Transcript, reason: str) -> Outcome:
    remaining = clock.remaining()
    remaining_line = (
        "Remaining time is unknown." if remaining is None else f"Remaining time is {remaining:.0f} seconds."
    )
    files = "\n".join(f"- {path}" for path in transcript.deliverable_paths) or "- none named"
    notes = "\n".join(f"- {note}" for note in transcript.notes) or "- none"
    message = (
        f"{reason}\n"
        f"Elapsed time is {clock.elapsed():.0f} seconds. {remaining_line}\n"
        f"Deliverables:\n{files}\n"
        f"Decision notes:\n{notes}"
    )
    return Outcome(final_message=message)


def _time_up(clock: Clock) -> bool:
    remaining = clock.remaining()
    return remaining is not None and remaining <= 0


def _past_outcome(clock: Clock, plan: PhasePlan) -> bool:
    return clock.elapsed() >= plan.outcome_by_sec


def _mark(budget: float, percent: int) -> float:
    return budget * percent / 100


def _parse_finish(_raw: dict[str, Any]) -> Action:
    return Finish()


def _parse_read(raw: dict[str, Any]) -> Action:
    path = _required_str(raw, "path")
    if path is None:
        return Unknown("read_file", "path must be a string")
    return ReadFile(path)


def _parse_exec(raw: dict[str, Any]) -> Action:
    command = _required_str(raw, "command")
    if command is None:
        return Unknown("exec", "command must be a string")
    return Exec(command)


def _parse_note(raw: dict[str, Any]) -> Action:
    text = _required_str(raw, "text")
    if text is None:
        return Unknown("note", "text must be a string")
    return Note(text)


def _write_action(raw: dict[str, Any]) -> Action:
    path = raw.get("path")
    content = raw.get("content")
    if not isinstance(path, str) or path == "" or not isinstance(content, str):
        return Unknown("write_file", "path and content must be strings")
    return WriteFile(path, content)


_PARSERS: dict[str, Callable[[dict[str, Any]], Action]] = {
    "exec": _parse_exec,
    "finish": _parse_finish,
    "note": _parse_note,
    "read_file": _parse_read,
    "write_file": _write_action,
}


def _required_str(raw: dict[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if not isinstance(value, str) or value == "":
        return None
    return value


async def _apply_tools(
    transcript: Transcript,
    calls: tuple[ToolCall, ...],
    *,
    bridge: Bridge,
    task: TaskMessage,
    clock: Clock,
    deliverables: tuple[Deliverable, ...],
) -> tuple[Transcript, bool]:
    outputs: list[ToolOutput] = []
    notes = transcript.notes
    for call in calls:
        if _time_up(clock):
            transcript = transcript.with_notes(notes).add_turn(Turn(None, calls, tuple(outputs)))
            return transcript, True
        action = parse_action(call)
        if isinstance(action, Note):
            notes = (*notes, action.text)
            outputs.append(ToolOutput(call.id, "noted"))
            continue
        text = await _run_action(action, bridge, task, clock, deliverables)
        outputs.append(ToolOutput(call.id, text[:_TOOL_CHARS]))
        if _time_up(clock):
            transcript = transcript.with_notes(notes).add_turn(Turn(None, calls, tuple(outputs)))
            return transcript, True
    turn = Turn(None, calls, tuple(outputs))
    return transcript.with_notes(notes).add_turn(turn), False


async def _run_action(
    action: Action,
    bridge: Bridge,
    task: TaskMessage,
    clock: Clock,
    deliverables: tuple[Deliverable, ...],
) -> str:
    if isinstance(action, WriteFile):
        return await _write(action, bridge, task, deliverables)
    if isinstance(action, ReadFile):
        return await _read(action, bridge, task)
    if isinstance(action, Exec):
        result = await bridge.exec(action.command, timeout_sec=_exec_timeout(clock, task))
        status = "timed out" if result.timed_out else f"exit {result.exit_code}"
        return f"{status}\n{result.output}"
    if isinstance(action, Note):
        return "noted"
    if isinstance(action, Finish):
        return "finish"
    return f"{action.name}: {action.detail}"


async def _write(action: WriteFile, bridge: Bridge, task: TaskMessage, deliverables: tuple[Deliverable, ...]) -> str:
    data = action.content.encode()
    item = match_deliverable(action.path, deliverables)
    if item is not None and not opens(item.suffix, data):
        return f"rejected because {item.path} would not open. The previous file is unchanged."
    path = task_path(task.workdir, action.path)
    wrote = await bridge.write_file(path, data)
    if not wrote:
        return f"write failed for {action.path}"
    return f"wrote {action.path}"


async def _read(action: ReadFile, bridge: Bridge, task: TaskMessage) -> str:
    data = await bridge.read_file(task_path(task.workdir, action.path))
    if data is None:
        return f"{action.path} is missing"
    try:
        return data.decode()
    except UnicodeDecodeError:
        return f"{action.path} is binary, {len(data)} bytes"


def _exec_timeout(clock: Clock, task: TaskMessage) -> int:
    cap = min(120, task.limits.exec_timeout_sec)
    remaining = clock.remaining()
    if remaining is None:
        return max(1, cap)
    return max(1, min(cap, int(remaining)))
