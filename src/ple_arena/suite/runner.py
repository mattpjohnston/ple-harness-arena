"""Run a harness on the synthetic suite and write a results file.

The scratch directory receives `workspace/` only. `grader.py`, `reference/`,
`task.json` and `mcp.json` stay on the host. The harness can see the task through the bridge.
"""

from __future__ import annotations

import importlib
import json
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ple_arena.interface import Clock, ExecResult, Harness, HttpResult, ModelClient, Outcome, TaskMessage
from ple_arena.suite.clock import ScaledClock
from ple_arena.suite.grading import GradeResult, load_grader, make_result
from ple_arena.suite.mcp import bind_mcp
from ple_arena.suite.models import OpenAIChatModel, load_scripted, require_model_env
from ple_arena.suite.tasks import TaskSpec, suite_root
from ple_arena.testing import LocalBridge


class RecordingBridge:
    """LocalBridge plus the first time the grader returns a positive score."""

    def __init__(self, inner: LocalBridge, clock: Clock, grade: Callable[[Path], GradeResult]) -> None:
        self.inner = inner
        self.clock = clock
        self._grade = grade
        self.first_valid: float | None = None
        self.logs: list[str] = inner.logs
        self.usage_records = inner.usage_records

    def note_if_valid(self) -> None:
        if self.first_valid is not None:
            return
        try:
            graded = self._grade(self.inner.workdir)
        except Exception:
            return
        if isinstance(graded, GradeResult) and graded.score > 0:
            self.first_valid = self.clock.elapsed()

    async def exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        return await self.inner.exec(command, timeout_sec)

    async def read_file(self, path: str) -> bytes | None:
        return await self.inner.read_file(path)

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        ok = await self.inner.write_file(path, content, append=append)
        if ok:
            self.note_if_valid()
        return ok

    async def http(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout_sec: int | None = None,
    ) -> HttpResult:
        return await self.inner.http(method, url, headers, body, timeout_sec)

    async def log(self, text: str) -> None:
        await self.inner.log(text)

    async def usage(self, model: str | None, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0) -> None:
        await self.inner.usage(model, input_tokens, output_tokens, cache_read_tokens)


def load_harness(name: str) -> Harness:
    if not name.isidentifier():
        msg = f"unknown harness {name}"
        raise ValueError(msg)
    module = importlib.import_module(f"ple_arena.harnesses.{name}")
    harness = getattr(module, "HARNESS", None)
    if not isinstance(harness, Harness):
        msg = f"ple_arena.harnesses.{name} does not expose HARNESS"
        raise TypeError(msg)
    return harness


def stage_workspace(task_root: Path, dest: Path) -> None:
    """Copy `workspace/` and nothing else. Grader and reference stay behind."""
    dest.mkdir(parents=True, exist_ok=True)
    workspace = task_root / "workspace"
    if not workspace.is_dir():
        return
    for path in workspace.rglob("*"):
        if not path.is_file():
            continue
        target = dest / path.relative_to(workspace)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


async def run_task(
    spec: TaskSpec,
    harness: Harness,
    model: ModelClient,
    *,
    time_scale: float,
) -> dict[str, Any]:
    message = TaskMessage(
        instruction=spec.instruction,
        workdir="/app",
        session="local",
        limits=spec.limits,
        mcp_servers=spec.mcp_servers,
    )
    budget = None if spec.limits.agent_timeout_sec is None else float(spec.limits.agent_timeout_sec)
    clock = ScaledClock(budget, time_scale)
    grader = load_grader(spec.root)
    scratch = Path(tempfile.mkdtemp(prefix=f"ple-{spec.id}-"))
    try:
        stage_workspace(spec.root, scratch)
        inner = LocalBridge(scratch, message, mcp=bind_mcp(spec))
        bridge = RecordingBridge(inner, clock, grader)
        bridge.note_if_valid()
        error: str | None = None
        try:
            outcome = await harness.run(message, bridge, model, clock)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            outcome = Outcome(final_message="", error=error)
        seconds = round(clock.elapsed(), 6)
        if error is None:
            error = outcome.error
        graded = grader(scratch)
        if not isinstance(graded, GradeResult):
            graded = make_result(0.0, hard_constraints_met=False)
        first = None if bridge.first_valid is None else round(bridge.first_valid, 6)
        return {
            "id": spec.id,
            "score": round(graded.score, 6),
            "hard_constraints_met": graded.hard_constraints_met,
            "seconds": seconds,
            "first_valid_deliverable_sec": first,
            "input_tokens": sum(record[1] for record in inner.usage_records),
            "output_tokens": sum(record[2] for record in inner.usage_records),
            "error": error,
        }
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


async def run_suite(
    harness: Harness,
    specs: Sequence[TaskSpec],
    *,
    model_kind: str,
    time_scale: float,
    out: Path,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    if model_kind not in {"scripted", "openai"}:
        msg = f"unknown model {model_kind}"
        raise ValueError(msg)
    openai: OpenAIChatModel | None = None
    if model_kind == "openai":
        base_url, api_key, model_name = require_model_env(env if env is not None else {})
        openai = OpenAIChatModel(base_url, api_key, model_name)
    fixtures = suite_root() / "fixtures"
    rows: list[dict[str, Any]] = []
    for spec in specs:
        if openai is not None:
            model: ModelClient = openai
        else:
            model = load_scripted(fixtures / f"{spec.id}.json")
        rows.append(await run_task(spec, harness, model, time_scale=time_scale))
    mean = sum(row["score"] for row in rows) / len(rows) if rows else 0.0
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H%MZ")
    off = _gen2_off(env)
    run_id = f"{stamp}-{harness.name}-{model_kind}"
    if off:
        run_id = f"{run_id}-off-{off.replace(' ', '').replace(',', '-')}"
    payload = {
        "run_id": run_id,
        "harness": harness.name,
        "commit": _git_commit(),
        "model": model_kind,
        "tasks": rows,
        "mean_score": round(mean, 6),
    }
    if off:
        payload["gen2_off"] = off
    _write_results(out, payload)
    return payload


def _gen2_off(env: Mapping[str, str] | None) -> str:
    if not env:
        return ""
    return env.get("PLE_ARENA_GEN2_OFF", "").strip()


def _write_results(out: Path, payload: dict[str, Any]) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json_text(payload), encoding="utf-8")


def json_text(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2) + "\n"


def _git_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=suite_root().parent,
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return result.stdout.strip() or "unknown"
