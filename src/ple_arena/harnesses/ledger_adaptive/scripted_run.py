from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any

from ple_arena.harnesses.ledger_adaptive import HARNESS
from ple_arena.interface import ModelReply, TaskMessage, ToolCall
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel

_NOTE = "plateau\nUNIT 10 m + 2 m\nSYMPY (x-1)*(x+1) == x**2 - 1\nOBJECTIVE 0.5\n"


def scripted_payload(commit: str, workdir: Path) -> dict[str, Any]:
    task = TaskMessage(instruction="Write /app/out/note.md with the checks.")
    bridge = LocalBridge(workdir, task)
    clock = FakeClock(budget_sec=21600)
    write = ToolCall("w", "write_file", json.dumps({"path": "/app/out/note.md", "content": _NOTE}))
    replies = [
        ModelReply(content="OBJECTIVE 0.5\n", tool_calls=(write,), input_tokens=10, output_tokens=5),
        ModelReply(content="OBJECTIVE 0.5\n", input_tokens=8, output_tokens=4),
        ModelReply(content="OBJECTIVE 0.5\n", input_tokens=6, output_tokens=3),
    ]
    outcome = asyncio.run(HARNESS.run(task, bridge, ScriptedModel(replies), clock))
    cost = _cost(outcome.final_message)
    score = 0.5 if outcome.error is None else 0.0
    elapsed = clock.elapsed()
    task_row = {
        "id": "ledger-adaptive-plateau",
        "score": score,
        "hard_constraints_met": outcome.error is None,
        "seconds": elapsed,
        "first_valid_deliverable_sec": elapsed if outcome.error is None else None,
        "input_tokens": cost["input_tokens"],
        "output_tokens": cost["output_tokens"],
        "error": outcome.error,
        "turns_used": cost["turns_used"],
        "tool_bytes_forwarded": cost["tool_bytes_forwarded"],
    }
    return {
        "run_id": "ledger_adaptive-scripted",
        "harness": "ledger_adaptive",
        "commit": commit,
        "model": "scripted",
        "tasks": [task_row],
        "mean_score": score,
    }


def _cost(message: str) -> dict[str, int]:
    block = message.split("ledger_adaptive_cost\n", 1)[1]
    parsed: dict[str, int] = {}
    for line in block.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        parsed[key] = int(value)
    return parsed


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--commit", required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        payload = scripted_payload(args.commit, Path(tmp))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2) + "\n")


if __name__ == "__main__":
    main()
