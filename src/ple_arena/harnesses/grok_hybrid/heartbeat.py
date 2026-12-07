"""Keep a long model call inside the 30-minute idle cutoff, and flush on cancel.

The egress proxy closes a connection that moves no bytes for 1800 seconds.
A long call is asked to stream. This loop logs a heartbeat while the call is
still running and time remains. On cancel, the in-flight call gets at most
6 seconds, leaving 4 seconds of PLE's 10-second window for `done`.
"""

from __future__ import annotations

import asyncio
from typing import Any

from ple_arena.interface import Bridge, Clock, ModelClient, ModelReply

PROXY_IDLE_SEC = 1800.0
HEARTBEAT_SEC = 600.0
CANCEL_WINDOW_SEC = 10.0
DONE_RESERVE_SEC = 4.0
CANCEL_FLUSH_SEC = CANCEL_WINDOW_SEC - DONE_RESERVE_SEC
ABANDON_SEC = 0.25
# A model that awaits a few real milliseconds must finish before an idle sleep
# advances a fake clock by HEARTBEAT_SEC.
_CALL_GRACE_SEC = 0.02


def cancelled(clock: Clock) -> bool:
    remaining = clock.remaining()
    return remaining is not None and remaining <= 0


async def complete_with_heartbeat(
    model: ModelClient,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    clock: Clock,
    bridge: Bridge,
) -> ModelReply | None:
    """The reply, or None when cancel won and the caller should flush `done`."""
    if cancelled(clock):
        return None
    call = asyncio.create_task(model.complete(messages, tools, stream=True))
    try:
        await _turn(call)
        if call.done():
            return await _result(call)
        while not call.done():
            await _turn(call)
            if call.done():
                break
            if cancelled(clock):
                return await _finish_or_drop(call, clock)
            await asyncio.wait({call}, timeout=_CALL_GRACE_SEC)
            if call.done():
                break
            step = None if cancelled(clock) else _idle_step(clock)
            if step is None:
                return await _finish_or_drop(call, clock)
            sleep_task = asyncio.create_task(clock.sleep(step))
            done, _pending = await asyncio.wait({call, sleep_task}, return_when=asyncio.FIRST_COMPLETED)
            if call in done:
                await _abandon(sleep_task)
                break
            await _abandon(sleep_task)
            if cancelled(clock):
                return await _finish_or_drop(call, clock)
            await bridge.log("heartbeat")
        return await _result(call)
    finally:
        await _abandon(call)


async def _finish_or_drop(call: asyncio.Task[ModelReply], clock: Clock) -> ModelReply | None:
    if call.done():
        return await _result(call)
    wait = asyncio.create_task(clock.sleep(CANCEL_FLUSH_SEC))
    done, _pending = await asyncio.wait({call, wait}, return_when=asyncio.FIRST_COMPLETED)
    if call in done:
        await _abandon(wait)
        return await _result(call)
    await _abandon(call)
    await _abandon(wait)
    return None


def _idle_step(clock: Clock) -> float | None:
    remaining = clock.remaining()
    if remaining is not None and remaining <= 0:
        return None
    step = HEARTBEAT_SEC
    if remaining is not None:
        step = min(step, remaining)
    if step <= 0:
        return None
    return step


async def _turn(call: asyncio.Task[ModelReply]) -> None:
    if not call.done():
        await asyncio.sleep(0)


async def _result(call: asyncio.Task[ModelReply]) -> ModelReply:
    return await call


async def _abandon(task: asyncio.Task[object]) -> None:
    if not task.done():
        task.cancel()
        await asyncio.wait({task}, timeout=ABANDON_SEC)
    if not task.done():
        return
    try:
        task.exception()
    except (asyncio.CancelledError, Exception):
        return
