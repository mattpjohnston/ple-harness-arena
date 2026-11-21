"""The contract every harness and the stress suite code against.

docs/interface.md explains each type. The shapes mirror the PLE serve protocol
(docs/upstream/protocol.md) so a thin adapter can run any harness on the real
evaluator later.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class Limits:
    agent_timeout_sec: int | None = 21600
    exec_timeout_sec: int = 600
    max_output_bytes: int = 100_000
    max_write_bytes: int = 10_000_000


@dataclass(frozen=True)
class McpServer:
    name: str
    url: str
    transport: str = "streamable-http"


@dataclass(frozen=True)
class TaskMessage:
    """The first message of a task, as the evaluator sends it."""

    instruction: str
    workdir: str = "/app"
    session: str = "local"
    limits: Limits = field(default_factory=Limits)
    mcp_servers: tuple[McpServer, ...] = ()


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    output: str
    truncated: bool = False
    timed_out: bool = False


@dataclass(frozen=True)
class HttpResult:
    ok: bool
    status: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    truncated: bool = False
    error: str | None = None


@runtime_checkable
class Bridge(Protocol):
    """The task container, as the harness sees it. Every call is one protocol request."""

    async def exec(self, command: str, timeout_sec: int | None = None) -> ExecResult: ...

    async def read_file(self, path: str) -> bytes | None:
        """File bytes, or None when the path is not a readable regular file."""
        ...

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool: ...

    async def http(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout_sec: int | None = None,
    ) -> HttpResult: ...

    async def log(self, text: str) -> None: ...

    async def usage(
        self, model: str | None, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0
    ) -> None: ...


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str  # JSON text, as OpenAI Chat Completions returns it


@dataclass(frozen=True)
class ModelReply:
    content: str | None
    tool_calls: tuple[ToolCall, ...] = ()
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    model: str | None = None


@runtime_checkable
class ModelClient(Protocol):
    """One chat completion. Messages and tools use the OpenAI Chat Completions shapes."""

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> ModelReply: ...


@runtime_checkable
class Clock(Protocol):
    """Task time. Harnesses read time only through this, so tests can run a 6-hour task in seconds."""

    def elapsed(self) -> float:
        """Seconds since the task message arrived."""
        ...

    def remaining(self) -> float | None:
        """Seconds left before the evaluator cancels, or None when untimed."""
        ...

    async def sleep(self, seconds: float) -> None: ...


@dataclass(frozen=True)
class Outcome:
    """What the harness ends with. The adapter turns it into a done (or error) message."""

    final_message: str
    error: str | None = None


@runtime_checkable
class Harness(Protocol):
    name: str

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome: ...
