"""Keep the model call inside the 30-minute idle cutoff, and flush on cancel.

The egress proxy closes a connection that moves no bytes for 1800 seconds.
A long call is asked to stream, and this loop emits a heartbeat if the call
is still idle. On cancel, an in-flight call gets at most 10 seconds.
"""

from __future__ import annotations

import asyncio
from typing import Any

from ple_arena.interface import Bridge, Clock, ModelClient, ModelReply

PROXY_IDLE_SEC = 1800.0
HEARTBEAT_SEC = 600.0
CANCEL_FLUSH_SEC = 10.0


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
    """The reply, or None when cancel won and the caller should flush."""
    if cancelled(clock):
        return None
    call = asyncio.create_task(
        model.complete(messages, tools, stream=True, heartbeat_sec=HEARTBEAT_SEC),
    )
    try:
        await asyncio.sleep(0)
        if call.done():
            return await call
        while not call.done():
            step = _idle_step(clock)
            if step is None:
                return await _finish_or_drop(call, clock)
            sleep_task = asyncio.create_task(clock.sleep(step))
            done, _pending = await asyncio.wait({call, sleep_task}, return_when=asyncio.FIRST_COMPLETED)
            if call in done:
                await _stop(sleep_task)
                break
            await _stop(sleep_task)
            await bridge.log("heartbeat")
            if cancelled(clock):
                return await _finish_or_drop(call, clock)
        return await call
    finally:
        await _stop(call)


async def _finish_or_drop(call: asyncio.Task[ModelReply], clock: Clock) -> ModelReply | None:
    if call.done():
        return await call
    wait = asyncio.create_task(clock.sleep(CANCEL_FLUSH_SEC))
    done, _pending = await asyncio.wait({call, wait}, return_when=asyncio.FIRST_COMPLETED)
    if call in done:
        await _stop(wait)
        return await call
    await _stop(call)
    await _stop(wait)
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


async def _stop(task: asyncio.Task[object]) -> None:
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return
