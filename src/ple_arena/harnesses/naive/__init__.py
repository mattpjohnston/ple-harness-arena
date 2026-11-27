"""One model call, then the reply is written to each path the instruction names."""

from __future__ import annotations

import re

from ple_arena.interface import Bridge, Clock, ModelClient, Outcome, TaskMessage

_WRITE = re.compile(r"Write (/app/[A-Za-z0-9_./-]+\.[A-Za-z0-9]+)")


class NaiveHarness:
    """Ask once and write the reply. No tool loop, no second pass, no time budget."""

    name = "naive"

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        reply = await model.complete([{"role": "user", "content": task.instruction}])
        await bridge.usage(reply.model, reply.input_tokens, reply.output_tokens, reply.cache_read_tokens)
        body = (reply.content or "").encode()
        paths = list(dict.fromkeys(_WRITE.findall(task.instruction)))
        if not paths:
            paths = [f"{task.workdir.rstrip('/')}/answer.txt"]
        for path in paths:
            await bridge.write_file(path, body)
        left = clock.remaining()
        note = ""
        if left is not None and left < 30:
            note = f" {left:.0f}s left on the clock."
        return Outcome(final_message=f"Wrote {len(paths)} file(s).{note}")


HARNESS = NaiveHarness()
