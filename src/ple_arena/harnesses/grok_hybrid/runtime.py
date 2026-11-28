"""Shared clock, usage, and chunked writes for both parent loops."""

from __future__ import annotations

from ple_arena.interface import Bridge, Clock, ModelReply

# The serve protocol accepts at most 10 MB in one write_file or read_file frame.
PROTOCOL_WRITE_LIMIT = 10_000_000
PROTOCOL_READ_LIMIT = 10_000_000
DIAGNOSTIC_STOP_MARGIN_SEC = 90.0


def out_of_time(clock: Clock, margin_sec: float) -> bool:
    remaining = clock.remaining()
    return remaining is not None and remaining < margin_sec


def task_shell(command: str) -> str:
    """Export the staged site, then run `command` as its own shell program.

    A prefix assignment only applies to one simple command. `if`, `for`, `&&`,
    and a second statement would otherwise lose `.wheels/site`.
    """
    return f'export PYTHONPATH="$PWD/.wheels/site${{PYTHONPATH:+:$PYTHONPATH}}"\n{command}'


async def report_usage(bridge: Bridge, reply: ModelReply) -> None:
    await bridge.usage(reply.model, reply.input_tokens, reply.output_tokens, reply.cache_read_tokens)


async def write_chunked(bridge: Bridge, path: str, data: bytes, limit: int) -> bool:
    """Write `data` in frames no larger than `limit` or the protocol cap."""
    frame = min(limit, PROTOCOL_WRITE_LIMIT)
    if frame < 1:
        return False
    if not data:
        return await bridge.write_file(path, b"")
    start = 0
    append = False
    while start < len(data):
        chunk = data[start : start + frame]
        if not await bridge.write_file(path, chunk, append=append):
            return False
        append = True
        start += len(chunk)
    return True
