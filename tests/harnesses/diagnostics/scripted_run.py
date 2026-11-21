"""Build results/w1-diagnostics.json from a scripted run.

The score is 1 when the harness finishes with the gate passed and the
deliverables meet the checks below. It is 0 otherwise. This is not a PLE
grade. The model is ScriptedModel, so the score shows that the scripted path
wrote the files and cleared the gate.

seconds and first_valid_deliverable_sec come from FakeClock. That clock stays
at 0 because the harness does not call sleep. The draft deliverable is written
before the first model call, so both numbers are 0.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ple_arena.harnesses.diagnostics import HARNESS
from ple_arena.harnesses.diagnostics.ple_diag.deliverable import check_deliverable_path
from ple_arena.harnesses.diagnostics.ple_diag.mesh import check_mesh_data
from ple_arena.interface import Outcome, TaskMessage, ToolCall
from ple_arena.testing import FakeClock, LocalBridge, ModelReply, ScriptedModel

_REPO = Path(__file__).resolve().parents[3]
_SKEWED = {
    "elements": [{"id": "bad", "nodes": [[0, 0], [1, 0], [1.2, 0.1], [0.2, 0.1]]}],
    "limits": {"max_aspect": 10, "max_skew": 0.5},
}
_SQUARE = {
    "elements": [{"id": "q", "nodes": [[0, 0], [1, 0], [1, 1], [0, 1]]}],
    "limits": {"max_aspect": 10, "max_skew": 0.5},
}


def build_results(commit: str) -> dict[str, Any]:
    tasks = [_calculation_memo(), _skewed_mesh_gate()]
    mean = sum(float(task["score"]) for task in tasks) / len(tasks)
    return {
        "run_id": "2026-11-21T1200Z-diagnostics-scripted",
        "harness": "diagnostics",
        "commit": commit,
        "model": "scripted",
        "tasks": tasks,
        "mean_score": mean,
    }


def _calculation_memo() -> dict[str, Any]:
    task = TaskMessage(instruction="Write the calculation memo to memo.md and the load table to loads.csv.")
    replies = [
        ModelReply(
            content=None,
            tool_calls=(ToolCall(id="c", name="check_deliverable", arguments=json.dumps({"path": "memo.md"})),),
            input_tokens=3,
            output_tokens=2,
            model="scripted",
        ),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="m",
                    name="write_file",
                    arguments=json.dumps({"path": "memo.md", "content": "Reaction is 12.5 kN.\n"}),
                ),
                ToolCall(
                    id="l",
                    name="write_file",
                    arguments=json.dumps({"path": "loads.csv", "content": "case,kn\nA,12.5\n"}),
                ),
            ),
            input_tokens=5,
            output_tokens=4,
            model="scripted",
        ),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="f",
                    name="finish",
                    arguments=json.dumps({"summary": "Memo and load table are written."}),
                ),
            ),
            input_tokens=6,
            output_tokens=3,
            model="scripted",
        ),
    ]
    workdir, outcome, bridge, clock = _run(task, replies)
    try:
        memo = (workdir / "memo.md").read_text()
        loads = (workdir / "loads.csv").read_text()
        hard = memo == "Reaction is 12.5 kN.\n" and loads == "case,kn\nA,12.5\n"
        return _record("calculation-memo", outcome, bridge, clock, hard)
    finally:
        shutil.rmtree(workdir)


def _skewed_mesh_gate() -> dict[str, Any]:
    task = TaskMessage(
        instruction="Review the mesh and write the note to report.md.\n\n[diagnostics]\nmesh: mesh.json\n"
    )
    replies = [
        ModelReply(content="The mesh looks fine.", input_tokens=4, output_tokens=3, model="scripted"),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="w",
                    name="write_file",
                    arguments=json.dumps({"path": "mesh.json", "content": json.dumps(_SQUARE)}),
                ),
            ),
            input_tokens=8,
            output_tokens=6,
            model="scripted",
        ),
        ModelReply(content="Mesh corrected.", input_tokens=9, output_tokens=2, model="scripted"),
    ]

    def seed(workdir: Path) -> None:
        (workdir / "mesh.json").write_text(json.dumps(_SKEWED))

    workdir, outcome, bridge, clock = _run(task, replies, seed)
    try:
        mesh_ok = check_mesh_data(json.loads((workdir / "mesh.json").read_text())).ok
        report_ok = check_deliverable_path(workdir / "report.md").ok
        return _record("skewed-mesh-gate", outcome, bridge, clock, mesh_ok and report_ok)
    finally:
        shutil.rmtree(workdir)


def _run(
    task: TaskMessage,
    replies: list[ModelReply],
    seed: Callable[[Path], None] | None = None,
) -> tuple[Path, Outcome, LocalBridge, FakeClock]:
    workdir = Path(tempfile.mkdtemp(prefix="diagnostics-scripted-"))
    if seed is not None:
        seed(workdir)
    bridge = LocalBridge(workdir, task)
    clock = FakeClock()
    outcome = asyncio.run(HARNESS.run(task, bridge, ScriptedModel(replies), clock))
    return workdir, outcome, bridge, clock


def _record(
    task_id: str,
    outcome: Outcome,
    bridge: LocalBridge,
    clock: FakeClock,
    hard_constraints_met: bool,
) -> dict[str, Any]:
    passed = hard_constraints_met and outcome.error is None and outcome.final_message.startswith("Diagnostics passed.")
    return {
        "id": task_id,
        "score": 1.0 if passed else 0.0,
        "hard_constraints_met": hard_constraints_met,
        "seconds": clock.elapsed(),
        "first_valid_deliverable_sec": clock.elapsed(),
        "input_tokens": sum(record[1] for record in bridge.usage_records),
        "output_tokens": sum(record[2] for record in bridge.usage_records),
        "error": outcome.error,
    }


def main() -> None:
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=_REPO, text=True).strip()
    payload = build_results(commit)
    path = _REPO / "results" / "w1-diagnostics.json"
    path.write_text(json.dumps(payload, indent=2) + "\n")


if __name__ == "__main__":
    main()
