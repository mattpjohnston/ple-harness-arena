"""One harness. The instruction picks the parent loop."""

from __future__ import annotations

import re

from ple_arena.harnesses.grok_hybrid.cross_check import run_cross_check
from ple_arena.harnesses.grok_hybrid.gate import run_diagnostics
from ple_arena.harnesses.grok_hybrid.plan import has_diagnostics
from ple_arena.harnesses.grok_hybrid.toolbelt import stage_solver_wheels
from ple_arena.interface import Bridge, Clock, ModelClient, Outcome, TaskMessage

_CROSS_LINE = re.compile(r"(?im)^\s*(?:deliverables?|write|output|save)\s*[:=]")


class GrokHybrid:
    name = "grok_hybrid"

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        await stage_solver_wheels(bridge, task)
        if _CROSS_LINE.search(task.instruction) and not has_diagnostics(task.instruction):
            return await run_cross_check(task, bridge, model, clock)
        return await run_diagnostics(task, bridge, model, clock)
