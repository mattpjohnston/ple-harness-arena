"""Write results/w1-time_budget.json from one scripted run.

The score is 1 when every named deliverable opens, and 0 otherwise. It is not a
PLE grade. Run from the repo root:

    uv run python tests/harnesses/time_budget/record_result.py
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ple_arena.harnesses.time_budget import HARNESS
from ple_arena.interface import ModelReply, TaskMessage, ToolCall
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "results" / "w1-time_budget.json"
TASK_ID = "synthetic-beam-memo"
INSTRUCTION = "Deliverables:\n- memo.md\n- loads.csv\n- calc.json\n"
_STEP_SEC = 5.0
ReplyFn = Callable[[list[dict[str, Any]]], ModelReply]


def main() -> None:
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    document = asyncio.run(_run(commit))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(document, indent=2) + "\n")


async def _run(commit: str) -> dict[str, object]:
    task = TaskMessage(instruction=INSTRUCTION, workdir="/app")
    clock = FakeClock(21600)
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        bridge = _RecordingBridge(workdir, task, clock)
        replies: list[ReplyFn] = [_writing_reply(clock), _finish_reply(clock)]
        outcome = await HARNESS.run(task, bridge, ScriptedModel(replies), clock)
        opened = {name: check((workdir / name).read_bytes()) for name, check in _CHECKS.items()}
        first = _first_complete(bridge.writes)
    score = 1.0 if all(opened.values()) and outcome.error is None else 0.0
    return {
        "run_id": "2026-11-21T0533Z-time_budget-scripted",
        "harness": "time_budget",
        "commit": commit,
        "model": "scripted",
        "tasks": [
            {
                "id": TASK_ID,
                "score": score,
                "hard_constraints_met": all(opened.values()),
                "seconds": clock.elapsed(),
                "first_valid_deliverable_sec": first,
                "input_tokens": sum(record[1] for record in bridge.usage_records),
                "output_tokens": sum(record[2] for record in bridge.usage_records),
                "error": outcome.error,
            }
        ],
        "mean_score": score,
    }


class _RecordingBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage, clock: FakeClock) -> None:
        super().__init__(workdir, task)
        self.clock = clock
        self.writes: list[tuple[float, str, bytes]] = []

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        self.writes.append((self.clock.elapsed(), path, bytes(content)))
        return await super().write_file(path, content, append=append)


def _writing_reply(clock: FakeClock) -> ReplyFn:
    def respond(_messages: list[dict[str, Any]]) -> ModelReply:
        clock.advance(_STEP_SEC)
        memo = "# Beam memo\n\nReaction is 10 kN.\n"
        calls = (
            ToolCall("1", "write_file", json.dumps({"path": "memo.md", "content": memo})),
            ToolCall("2", "write_file", json.dumps({"path": "loads.csv", "content": "name,value_kN\nreaction,10\n"})),
            ToolCall("3", "write_file", json.dumps({"path": "calc.json", "content": '{"reaction_kN": 10}\n'})),
        )
        return ModelReply(content=None, tool_calls=calls, input_tokens=120, output_tokens=80, model="scripted")

    return respond


def _finish_reply(clock: FakeClock) -> ReplyFn:
    def respond(_messages: list[dict[str, Any]]) -> ModelReply:
        clock.advance(_STEP_SEC)
        call = ToolCall("4", "finish", "{}")
        return ModelReply(content=None, tool_calls=(call,), input_tokens=40, output_tokens=8, model="scripted")

    return respond


def _text_opens(data: bytes) -> bool:
    try:
        return data.decode().strip() != ""
    except UnicodeDecodeError:
        return False


def _csv_opens(data: bytes) -> bool:
    try:
        rows = list(csv.reader(io.StringIO(data.decode())))
    except UnicodeDecodeError:
        return False
    return bool(rows) and bool(rows[0])


def _json_opens(data: bytes) -> bool:
    try:
        json.loads(data.decode())
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return True


_CHECKS: dict[str, Callable[[bytes], bool]] = {
    "memo.md": _text_opens,
    "loads.csv": _csv_opens,
    "calc.json": _json_opens,
}


def _first_complete(writes: list[tuple[float, str, bytes]]) -> float | None:
    seen: dict[str, float] = {}
    for at, path, payload in writes:
        for name, check in _CHECKS.items():
            if name not in seen and path.endswith("/" + name) and check(payload):
                seen[name] = at
    if set(seen) != set(_CHECKS):
        return None
    return max(seen.values())


if __name__ == "__main__":
    main()
