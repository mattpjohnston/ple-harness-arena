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
from ple_arena.harnesses.ledger_adaptive.gate import deliverable_text, file_ok, verify_deliverables
from ple_arena.harnesses.ledger_adaptive.policy import (
    HARD_TURN_CAP,
    CostRecord,
    Seal,
    clock_blocked,
    marginal_stop,
    parse_objective,
)
from ple_arena.harnesses.ledger_adaptive.staging import stage_artifacts
from ple_arena.interface import Bridge, Clock, ModelClient, ModelReply, Outcome, TaskMessage

_SYSTEM = (
    "Write every deliverable the instruction names. "
    "Each finished package needs a line `UNIT <expression>` whose added terms share dimensions, "
    "and a line `SYMPY <lhs> == <rhs>` that is a symbolic identity. "
    "Put `OBJECTIVE <number>` on its own line in the deliverable file. "
    "The score is read from that file, so a line in the chat does not count. "
    "A later package replaces the sealed one only when its own bytes score higher and the checks pass. "
    "Group shell and file work in the batch tool. "
    "Tools you leave unused for several turns drop out of the catalogue."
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
        history: list[dict[str, Any]] = []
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
                reply = await self.model.complete(
                    _messages(self.task.instruction, card, _older_tools_short(history)),
                    tools,
                )
            except Exception as exc:
                blown = type(exc).__name__
                reason = "error"
                break
            await self.bridge.usage(reply.model, reply.input_tokens, reply.output_tokens, reply.cache_read_tokens)
            input_tokens += reply.input_tokens
            output_tokens += reply.output_tokens
            history.extend(
                await run_tool_calls(reply, self.bridge, self.mcp, last_used, turns, workdir=self.task.workdir)
            )
            seal, failed = await _settle(
                self.bridge,
                self.paths,
                seal,
                gains,
                explored=bool(reply.tool_calls),
                wrote=_wrote(reply),
                limit=self.task.limits.max_write_bytes,
            )
            turns += 1
            if failed:
                blown = "rollback failed"
                reason = "rollback"
                break
        if seal is None and await _restore_unparsed(self.bridge, self.paths):
            blown = blown or "rollback failed"
        cost = CostRecord(turns, tool_bytes, input_tokens, output_tokens)
        await self.bridge.log(json.dumps({"ledger_adaptive_cost": cost.as_dict()}, sort_keys=True))
        return _outcome(reason, seal, cost, blown)


async def _settle(
    bridge: Bridge,
    paths: list[str],
    seal: Seal | None,
    gains: list[float],
    *,
    explored: bool,
    wrote: bool,
    limit: int,
) -> tuple[Seal | None, bool]:
    try:
        current = {path: await bridge.read_file(path) or b"" for path in paths}
        gate = verify_deliverables(current)
        scored = parse_objective(deliverable_text(current))
    except Exception:
        if seal is None:
            return None, False
        return seal, not await _restore(bridge, seal, limit)
    promoted = _promote(gate.passed, scored, seal, current, gains)
    if promoted is not None:
        return promoted, False
    if seal is None:
        return None, False
    same = all(current.get(path) == payload for path, payload in seal.files.items())
    if same:
        if wrote or not explored:
            gains.append(0.0)
        return seal, False
    gains.append(0.0)
    return seal, not await _restore(bridge, seal, limit)


def _promote(
    passed: bool,
    scored: float | None,
    seal: Seal | None,
    current: dict[str, bytes],
    gains: list[float],
) -> Seal | None:
    if not passed:
        return None
    saved = {path: bytes(payload) for path, payload in current.items()}
    if scored is None:
        if seal is not None:
            return None
        gains.append(0.0)
        return Seal(0.0, saved)
    if seal is not None and scored <= seal.objective:
        return None
    previous = 0.0 if seal is None else seal.objective
    gains.append(scored - previous)
    return Seal(scored, saved)


def _wrote(reply: ModelReply) -> bool:
    for call in reply.tool_calls:
        if call.name == "write_file":
            return True
        if call.name == "batch" and "write_file" in call.arguments:
            return True
    return False


async def _restore(bridge: Bridge, seal: Seal, limit: int) -> bool:
    ok = True
    for path, payload in seal.files.items():
        if not await _put_limited(bridge, path, payload, limit):
            ok = False
    return ok


async def _put_limited(bridge: Bridge, path: str, payload: bytes, limit: int) -> bool:
    if limit <= 0:
        return False
    try:
        if len(payload) <= limit:
            return bool(await bridge.write_file(path, payload))
        if not await bridge.write_file(path, payload[:limit]):
            return False
        offset = limit
        while offset < len(payload):
            if not await bridge.write_file(path, payload[offset : offset + limit], append=True):
                return False
            offset += limit
    except Exception:
        return False
    return True


async def _restore_unparsed(bridge: Bridge, paths: list[str]) -> bool:
    failed = False
    for path in paths:
        try:
            current = await bridge.read_file(path)
        except Exception:
            failed = True
            continue
        if file_ok(path, current):
            continue
        try:
            wrote = await bridge.write_file(path, draft_bytes(path))
        except Exception:
            failed = True
            continue
        if not wrote:
            failed = True
    return failed


def _messages(instruction: str, card: str, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": instruction + "\n\n" + card},
        *history,
    ]


def _older_tools_short(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    last = -1
    for index, message in enumerate(history):
        if message.get("role") == "assistant":
            last = index
    shown: list[dict[str, Any]] = []
    for index, message in enumerate(history):
        if message.get("role") == "tool" and index < last:
            content = str(message.get("content", "")).split("\n", 1)[0][:160]
            shown.append({**message, "content": content})
        else:
            shown.append(message)
    return shown


def _state_card(seal: Seal | None, gains: list[float], paths: list[str]) -> str:
    sealed = "none" if seal is None else str(seal.objective)
    shown = ",".join(str(gain) for gain in gains[-4:]) or "none"
    waiting = seal is None
    return f"state\nsealed={sealed}\ngate_waiting={waiting}\ngains={shown}\ndeliverables={','.join(paths)}"


def _outcome(reason: str, seal: Seal | None, cost: CostRecord, blown: str | None) -> Outcome:
    sealed = "none" if seal is None else str(seal.objective)
    error = blown if blown is not None else (None if seal is not None else "verification gate did not pass")
    return Outcome(final_message=f"Stopped ({reason}). Sealed objective {sealed}.\n\n{cost.block()}", error=error)
