from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from ple_arena.harnesses.ledger_adaptive.actions import run_tool_calls
from ple_arena.harnesses.ledger_adaptive.catalogue import (
    McpTool,
    load_mcp_tools,
    offered_names,
    openai_tools,
    tool_json_size,
)
from ple_arena.harnesses.ledger_adaptive.drafts import discover_deliverables, draft_bytes, ensure_drafts
from ple_arena.harnesses.ledger_adaptive.gate import file_ok, verify_deliverables
from ple_arena.harnesses.ledger_adaptive.policy import (
    HARD_TURN_CAP,
    CostRecord,
    Seal,
    clock_blocked,
    marginal_stop,
    parse_objective,
)
from ple_arena.harnesses.ledger_adaptive.staging import stage_artifacts
from ple_arena.interface import Bridge, Clock, ModelClient, Outcome, TaskMessage

_SYSTEM = (
    "Write every deliverable the instruction names. "
    "Each finished package needs a line `UNIT <expression>` whose added terms share dimensions, "
    "and a line `SYMPY <lhs> == <rhs>` that is a symbolic identity. "
    "Put `OBJECTIVE <number>` on its own line when the package is a new best. "
    "Group shell and file work in the batch tool. "
    "Tools you do not use drop out of later turns."
)


class LedgerAdaptive:
    name = "ledger_adaptive"

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        paths = discover_deliverables(task.instruction, task.workdir)
        await stage_artifacts(bridge, task.workdir, paths)
        await ensure_drafts(bridge, paths)
        mcp = await load_mcp_tools(bridge, task.mcp_servers)
        return await _Loop(task, bridge, model, clock, paths, mcp).finish()


@dataclass
class _Loop:
    task: TaskMessage
    bridge: Bridge
    model: ModelClient
    clock: Clock
    paths: list[str]
    mcp: dict[str, McpTool]

    async def finish(self) -> Outcome:
        gains: list[float] = []
        seal: Seal | None = None
        last_used: dict[str, int] = {}
        turns = 0
        tool_bytes = 0
        input_tokens = 0
        output_tokens = 0
        previous: list[dict[str, Any]] = []
        reason = "hard_cap"
        blown: str | None = None
        while turns < HARD_TURN_CAP:
            if clock_blocked(self.clock.remaining(), self.task.limits.agent_timeout_sec):
                reason = "clock"
                break
            best = None if seal is None else seal.objective
            if marginal_stop(gains, best):
                reason = "marginal"
                break
            names = offered_names(list(self.mcp), last_used, turns)
            tools = openai_tools(names, self.mcp)
            tool_bytes += tool_json_size(tools)
            card = _state_card(seal, gains, self.paths)
            try:
                reply = await self.model.complete(_messages(self.task.instruction, card, previous), tools)
            except Exception as exc:
                blown = type(exc).__name__
                reason = "error"
                break
            await self.bridge.usage(reply.model, reply.input_tokens, reply.output_tokens, reply.cache_read_tokens)
            input_tokens += reply.input_tokens
            output_tokens += reply.output_tokens
            previous = await run_tool_calls(reply, self.bridge, self.mcp, last_used, turns)
            seal = await _settle(self.bridge, self.paths, seal, gains, reply.content)
            turns += 1
        if seal is None:
            await _restore_unparsed(self.bridge, self.paths)
        cost = CostRecord(turns, tool_bytes, input_tokens, output_tokens)
        await self.bridge.log(json.dumps({"ledger_adaptive_cost": cost.as_dict()}, sort_keys=True))
        return _outcome(reason, seal, cost, blown)


async def _settle(
    bridge: Bridge,
    paths: list[str],
    seal: Seal | None,
    gains: list[float],
    content: str | None,
) -> Seal | None:
    current = {path: await bridge.read_file(path) or b"" for path in paths}
    gate = verify_deliverables(current)
    objective = parse_objective(content)
    if gate.passed and objective is not None and (seal is None or objective > seal.objective):
        previous = 0.0 if seal is None else seal.objective
        gains.append(objective - previous)
        return Seal(objective, {path: bytes(payload) for path, payload in current.items()})
    if seal is not None:
        gains.append(0.0)
        for path, payload in seal.files.items():
            await bridge.write_file(path, payload)
    return seal


async def _restore_unparsed(bridge: Bridge, paths: list[str]) -> None:
    for path in paths:
        if not file_ok(path, await bridge.read_file(path)):
            await bridge.write_file(path, draft_bytes(path))


def _messages(instruction: str, card: str, previous: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": instruction[:4000] + "\n\n" + card},
        *previous,
    ]


def _state_card(seal: Seal | None, gains: list[float], paths: list[str]) -> str:
    sealed = "none" if seal is None else str(seal.objective)
    shown = ",".join(str(gain) for gain in gains[-4:]) or "none"
    waiting = seal is None
    return f"state\nsealed={sealed}\ngate_waiting={waiting}\ngains={shown}\ndeliverables={','.join(paths)}"


def _outcome(reason: str, seal: Seal | None, cost: CostRecord, blown: str | None) -> Outcome:
    sealed = "none" if seal is None else str(seal.objective)
    error = blown if blown is not None else (None if seal is not None else "verification gate did not pass")
    return Outcome(final_message=f"Stopped ({reason}). Sealed objective {sealed}.\n\n{cost.block()}", error=error)
