"""The message history for one task.

Pinned text is the task instruction, the deliverable list, the decision notes,
and the latest phase instruction. Compaction replaces old tool output and then
drops old turns. It does not remove pinned text.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any

from ple_arena.interface import ToolCall

SYSTEM = (
    "You are a physical-engineering agent with a fixed time budget. "
    "Valid drafts of every deliverable are already on disk. "
    "Improve those files and keep each one in a format that opens. "
    "Use the tools. Do not search the web. "
    "Call finish when the files are as good as this phase allows."
)
_STUB_PREFIX = "[compacted tool output "
_MAX_NOTES = 24
_NOTE_CHARS = 200


@dataclass(frozen=True)
class ToolOutput:
    call_id: str
    content: str


@dataclass(frozen=True)
class Turn:
    content: str | None
    tool_calls: tuple[ToolCall, ...]
    outputs: tuple[ToolOutput, ...]


@dataclass(frozen=True)
class Transcript:
    instruction: str
    deliverable_paths: tuple[str, ...]
    notes: tuple[str, ...]
    latest_instruction: str
    turns: tuple[Turn, ...]

    def with_notes(self, notes: tuple[str, ...]) -> Transcript:
        return replace(self, notes=bound_notes(notes))

    def with_latest(self, latest_instruction: str) -> Transcript:
        return replace(self, latest_instruction=latest_instruction)

    def add_turn(self, turn: Turn) -> Transcript:
        return replace(self, turns=(*self.turns, turn))

    def messages(self) -> list[dict[str, Any]]:
        listed = "\n".join(f"- {path}" for path in self.deliverable_paths) or "- none named"
        noted = "\n".join(f"- {note}" for note in self.notes) or "- none"
        rendered: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": self.instruction},
            {"role": "user", "content": f"Deliverables:\n{listed}"},
            {"role": "user", "content": f"Decision notes:\n{noted}"},
            {"role": "user", "content": self.latest_instruction},
        ]
        for turn in self.turns:
            assistant: dict[str, Any] = {"role": "assistant", "content": turn.content}
            if turn.tool_calls:
                assistant["tool_calls"] = [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": call.arguments},
                    }
                    for call in turn.tool_calls
                ]
            rendered.append(assistant)
            rendered.extend(
                {"role": "tool", "tool_call_id": output.call_id, "content": output.content} for output in turn.outputs
            )
        return rendered

    def compact(self, token_budget: int) -> Transcript:
        """Drop old tool output until the rendered history fits the token budget.

        Pinned messages stay even when they alone exceed the budget. A budget
        smaller than the pinned text cannot be met without deleting the instruction.
        """
        if estimate_tokens(self.messages()) <= token_budget:
            return self
        turns = list(self.turns)
        if len(turns) > 1:
            turns = [_stub_outputs(turn) for turn in turns[:-1]] + [turns[-1]]
        transcript = replace(self, turns=tuple(turns))
        if estimate_tokens(transcript.messages()) <= token_budget:
            return transcript
        turns = [_stub_outputs(turn) for turn in turns]
        transcript = replace(self, turns=tuple(turns))
        while turns and estimate_tokens(transcript.messages()) > token_budget:
            turns = turns[1:]
            transcript = replace(self, turns=tuple(turns))
        return transcript


def bound_notes(notes: tuple[str, ...]) -> tuple[str, ...]:
    trimmed = tuple(note[:_NOTE_CHARS] for note in notes)
    drafted = tuple(note for note in trimmed if note.startswith(("Drafted ", "Kept existing ")))
    others = tuple(note for note in trimmed if note not in drafted)
    room = max(0, _MAX_NOTES - len(drafted))
    kept = others[-room:] if room else ()
    return drafted + kept


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    """One token per four characters of role, content, and tool-call JSON. Minimum 1."""
    chars = sum(_message_chars(message) for message in messages)
    return max(1, chars // 4)


def _message_chars(message: dict[str, Any]) -> int:
    total = len(str(message.get("role", "")))
    content = message.get("content")
    if isinstance(content, str):
        total += len(content)
    name = message.get("name")
    if isinstance(name, str):
        total += len(name)
    tool_calls = message.get("tool_calls")
    if tool_calls is not None:
        total += len(json.dumps(tool_calls))
    call_id = message.get("tool_call_id")
    if isinstance(call_id, str):
        total += len(call_id)
    return total


def _stub_outputs(turn: Turn) -> Turn:
    outputs = tuple(
        output
        if output.content.startswith(_STUB_PREFIX)
        else ToolOutput(output.call_id, f"{_STUB_PREFIX}{len(output.content)} chars]")
        for output in turn.outputs
    )
    return replace(turn, outputs=outputs)
