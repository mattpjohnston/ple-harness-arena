"""On cancel the evaluator keeps the socket open for ten seconds
(docs/upstream/protocol.md section 4). The flush stops one second sooner,
and a stalled cleanup is cut inside the time still left, so done is sent
while that socket is still open.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import os
import re
from collections.abc import Callable

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from ple_arena.interface import Harness, ModelClient, Outcome
from ple_arena.serve.bridge import ProtocolBridge
from ple_arena.serve.model import model_from_env
from ple_arena.serve.protocol import (
    CANCEL_CLEANUP_SEC,
    CANCEL_FLUSH_SEC,
    MAX_FRAME_BYTES,
    Cancel,
    ProtocolError,
    TaskMessage,
    oneway_frame,
    parse_incoming,
)

_HARNESS_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_FALLBACK = "Stopped after cancel. Deliverables already written are in the workdir."


class TaskClock:
    def __init__(self, budget_sec: float | None) -> None:
        self._start = asyncio.get_running_loop().time()
        self._budget = budget_sec
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def elapsed(self) -> float:
        return asyncio.get_running_loop().time() - self._start

    def remaining(self) -> float | None:
        if self._cancelled:
            return 0.0
        if self._budget is None:
            return None
        return max(0.0, self._budget - self.elapsed())

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))


async def listen(host: str, port: int, harness: Harness, model: ModelClient) -> Server:
    async def handler(socket: ServerConnection) -> None:
        await run_session(socket, harness, model)

    return await serve(
        handler,
        host,
        port,
        max_size=MAX_FRAME_BYTES,
        ping_interval=None,
        compression=None,
    )


async def serve_forever(host: str, port: int, open_harness: Callable[[], Harness], model: ModelClient) -> None:
    async def handler(socket: ServerConnection) -> None:
        try:
            harness = open_harness()
        except Exception as exc:
            await _reject(socket, str(exc))
            return
        await run_session(socket, harness, model)

    async with serve(
        handler,
        host,
        port,
        max_size=MAX_FRAME_BYTES,
        ping_interval=None,
        compression=None,
    ):
        await asyncio.Future()


async def run_session(socket: ServerConnection, harness: Harness, model: ModelClient) -> None:
    try:
        task = await _recv_task(socket)
    except (ConnectionClosed, ProtocolError, TimeoutError):
        return
    clock = TaskClock(None if task.limits.agent_timeout_sec is None else float(task.limits.agent_timeout_sec))
    bridge = ProtocolBridge(socket, clock, task.limits)
    reader = asyncio.create_task(_read(socket, bridge))
    runner = asyncio.create_task(_invoke(harness, task, bridge, model, clock))
    try:
        outcome = await _outcome_or_flush(runner, bridge)
        await bridge.send_outcome(outcome.final_message, outcome.error)
    except ConnectionClosed:
        bridge.fail_all("connection closed")
    finally:
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reader


def harness_from_env() -> Harness:
    name = os.environ.get("PLE_HARNESS", "").strip()
    if _HARNESS_NAME.fullmatch(name) is None:
        raise ProtocolError("PLE_HARNESS is not set to a harness name")
    module = importlib.import_module(f"ple_arena.harnesses.{name}")
    harness = getattr(module, "HARNESS", None)
    if not isinstance(harness, Harness):
        raise ProtocolError(f"{name} has no HARNESS")
    return harness


def main() -> None:
    port_text = os.environ.get("PORT", "")
    if not port_text.isdigit():
        raise SystemExit("PORT is required")
    harness = _required_harness()

    def open_harness() -> Harness:
        return harness

    asyncio.run(serve_forever("0.0.0.0", int(port_text), open_harness, model_from_env()))


def _required_harness() -> Harness:
    try:
        return harness_from_env()
    except Exception as exc:
        raise SystemExit(f"PLE_HARNESS cannot be loaded: {exc}") from exc


async def _recv_task(socket: ServerConnection) -> TaskMessage:
    raw = await asyncio.wait_for(socket.recv(), 120)
    if not isinstance(raw, str):
        raise ProtocolError("binary frame")
    incoming = parse_incoming(raw)
    if isinstance(incoming, TaskMessage):
        return incoming
    if isinstance(incoming, Cancel):
        raise ProtocolError("cancel before task")
    raise ProtocolError("expected a task message")


async def _read(socket: ServerConnection, bridge: ProtocolBridge) -> None:
    try:
        async for raw in socket:
            if isinstance(raw, str):
                bridge.feed(raw)
    except ConnectionClosed:
        pass
    finally:
        bridge.fail_all("connection closed")


async def _invoke(
    harness: Harness,
    task: TaskMessage,
    bridge: ProtocolBridge,
    model: ModelClient,
    clock: TaskClock,
) -> Outcome:
    try:
        return await harness.run(task, bridge, model, clock)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        return Outcome(final_message="", error=f"{type(exc).__name__}: {exc}")


async def _outcome_or_flush(runner: asyncio.Task[Outcome], bridge: ProtocolBridge) -> Outcome:
    notice = asyncio.create_task(bridge.until_cancelled())
    try:
        await asyncio.wait({runner, notice}, return_when=asyncio.FIRST_COMPLETED)
        if runner.done():
            return runner.result()
        try:
            return await asyncio.wait_for(asyncio.shield(runner), CANCEL_FLUSH_SEC)
        except TimeoutError:
            return await _stop(runner, bridge)
    finally:
        notice.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await notice


async def _stop(runner: asyncio.Task[Outcome], bridge: ProtocolBridge) -> Outcome:
    runner.cancel()
    done, _pending = await asyncio.wait({runner}, timeout=CANCEL_CLEANUP_SEC)
    if runner in done:
        try:
            return runner.result()
        except asyncio.CancelledError:
            pass
    summary = bridge.logs[-1] if bridge.logs else _FALLBACK
    return Outcome(final_message=summary)


async def _reject(socket: ServerConnection, message: str) -> None:
    try:
        await socket.send(oneway_frame("error", {"message": message}))
    except ConnectionClosed:
        return
