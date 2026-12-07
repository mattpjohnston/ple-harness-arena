"""One harness. The instruction picks the parent loop."""

from __future__ import annotations

import asyncio

from ple_arena.harnesses.grok_hybrid.cross_check import cross_check_applies, run_cross_check
from ple_arena.harnesses.grok_hybrid.gate import run_diagnostics, write_initial_drafts
from ple_arena.harnesses.grok_hybrid.heartbeat import cancelled
from ple_arena.harnesses.grok_hybrid.runtime import DIAGNOSTIC_STOP_MARGIN_SEC, out_of_time
from ple_arena.harnesses.grok_hybrid.toolbelt import stage_solver_wheels
from ple_arena.interface import Bridge, Clock, ModelClient, Outcome, TaskMessage


class GrokHybrid:
    name = "grok_hybrid"

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        try:
            if cancelled(clock):
                return Outcome(final_message="Cancelled. Files already written were left in place.")
            try:
                await write_initial_drafts(bridge, task)
            except RuntimeError as exc:
                return Outcome(final_message=str(exc), error=str(exc))
            if not out_of_time(clock, DIAGNOSTIC_STOP_MARGIN_SEC):
                await stage_solver_wheels(bridge, task, clock)
            if task.mcp_servers:
                return await run_diagnostics(task, bridge, model, clock)
            if cross_check_applies(task.instruction):
                return await run_cross_check(task, bridge, model, clock)
            return await run_diagnostics(task, bridge, model, clock)
        except asyncio.CancelledError:
            return Outcome(final_message="Cancelled. Files already written were left in place.")
