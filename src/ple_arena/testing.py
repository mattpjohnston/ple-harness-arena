"""Small offline doubles so harness tests need no model, network or container.

LocalBridge runs commands in a scratch directory with subprocess. It is a test
double, not a sandbox: never point it at a real task's graders or at files
outside the scratch directory. The stress suite's runner (docs/interface.md)
builds on these.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ple_arena.interface import ExecResult, HttpResult, ModelReply, TaskMessage
from ple_arena.paths import relative_to_workdir


class LocalBridge:
    def __init__(self, workdir: Path, task: TaskMessage) -> None:
        self.workdir = workdir.resolve()
        self.task = task
        self.logs: list[str] = []
        self.usage_records: list[tuple[str | None, int, int, int]] = []

    def _path(self, path: str) -> Path:
        relative = relative_to_workdir(path, self.task.workdir)
        if relative is None:
            msg = f"path escapes the scratch directory: {path}"
            raise PermissionError(msg)
        resolved = (self.workdir / relative).resolve()
        if not resolved.is_relative_to(self.workdir):
            msg = f"path escapes the scratch directory: {path}"
            raise PermissionError(msg)
        return resolved

    async def exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        limits = self.task.limits
        timeout = min(timeout_sec or 120, limits.exec_timeout_sec)
        proc = await asyncio.create_subprocess_exec(
            "bash",
            "-c",
            command,
            cwd=self.workdir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return ExecResult(exit_code=124, output="", timed_out=True)
        text = out.decode("utf-8", errors="replace")
        cap = limits.max_output_bytes
        truncated = len(text.encode()) > cap
        if truncated:
            half = cap // 2
            text = text[:half] + "\n...\n" + text[-half:]
        return ExecResult(exit_code=proc.returncode or 0, output=text, truncated=truncated)

    async def read_file(self, path: str) -> bytes | None:
        try:
            p = self._path(path)
        except PermissionError:
            return None
        return p.read_bytes() if p.is_file() else None

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        if len(content) > self.task.limits.max_write_bytes:
            return False
        try:
            p = self._path(path)
        except PermissionError:
            return False
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("ab" if append else "wb") as f:
            f.write(content)
        return True

    async def http(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout_sec: int | None = None,
    ) -> HttpResult:
        del method, headers, body, timeout_sec
        return HttpResult(ok=False, error=f"no MCP server at {url} in local runs")

    async def log(self, text: str) -> None:
        self.logs.append(text)

    async def usage(self, model: str | None, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0) -> None:
        self.usage_records.append((model, input_tokens, output_tokens, cache_read_tokens))


@dataclass
class ScriptedModel:
    """Replays fixed replies in order. A callable reply sees the messages so far."""

    replies: Sequence[ModelReply | Callable[[list[dict[str, Any]]], ModelReply]]
    calls: list[list[dict[str, Any]]] = field(default_factory=list)

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> ModelReply:
        del tools, options
        if len(self.calls) >= len(self.replies):
            msg = "ScriptedModel ran out of replies"
            raise RuntimeError(msg)
        reply = self.replies[len(self.calls)]
        self.calls.append(list(messages))
        return reply if isinstance(reply, ModelReply) else reply(messages)


class FakeClock:
    """Time moves only when the harness sleeps or a test calls advance()."""

    def __init__(self, budget_sec: float | None = 21600) -> None:
        self._now = 0.0
        self._budget = budget_sec

    def elapsed(self) -> float:
        return self._now

    def remaining(self) -> float | None:
        return None if self._budget is None else max(0.0, self._budget - self._now)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(0)
        self._now += max(0.0, seconds)

    def advance(self, seconds: float) -> None:
        self._now += seconds


class WallClock:
    def __init__(self, budget_sec: float | None) -> None:
        self._start = time.monotonic()
        self._budget = budget_sec

    def elapsed(self) -> float:
        return time.monotonic() - self._start

    def remaining(self) -> float | None:
        return None if self._budget is None else max(0.0, self._budget - self.elapsed())

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
