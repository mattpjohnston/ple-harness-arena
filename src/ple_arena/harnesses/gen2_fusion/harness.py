from __future__ import annotations

import os
import shlex
from collections.abc import Mapping
from enum import Enum
from typing import Any

from ple_arena.harnesses.gen2_fusion.policy import Branch, policy_from_env
from ple_arena.harnesses.gen2_fusion.spec import TaskSpec, critique, model_overlay, parse_spec, score_files
from ple_arena.harnesses.grok_hybrid import HARNESS as PARENT
from ple_arena.interface import Bridge, Clock, ModelClient, ModelReply, Outcome, TaskMessage

_STOP_MARGIN_SEC = 30.0
_PRIORITY = {"parent": 2, "model": 1, "critic": 0}


class Phase(Enum):
    SOLVE = "solve"
    BRANCH = "branch"
    SEAL = "seal"


class OneReply:
    def __init__(self, inner: ModelClient) -> None:
        self._inner = inner
        self.reply: ModelReply | None = None

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> ModelReply:
        if self.reply is not None:
            return self.reply
        reply = await self._inner.complete(messages, tools=tools, **options)
        self.reply = reply
        return reply


class Gen2Fusion:
    name = "gen2_fusion"

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        policy = policy_from_env(os.environ)
        phase = Phase.SOLVE
        await bridge.log(phase.value)
        one_reply = OneReply(model)
        solved = await PARENT.run(task, bridge, one_reply, clock)
        if _low(clock):
            return _sealed(solved, "Sealed the parent files. Time left is below the stop margin.")
        spec = parse_spec(task.instruction)
        if not spec.paths:
            return solved
        phase = Phase.BRANCH
        await bridge.log(phase.value)
        reply = "" if one_reply.reply is None or one_reply.reply.content is None else one_reply.reply.content
        parent_files = await _read(bridge, spec.paths)
        candidates: dict[str, Mapping[str, bytes]] = {"parent": parent_files}
        if policy.allows(Branch.MODEL):
            candidates["model"] = model_overlay(parent_files, reply, spec)
        if policy.allows(Branch.CRITIC):
            candidates["critic"] = critique(parent_files, reply, spec)
        scores = {name: score_files(files, spec) for name, files in candidates.items()}
        winner = max(scores, key=lambda name: (scores[name], _PRIORITY[name]))
        await _record(bridge, spec, candidates, winner)
        phase = Phase.SEAL
        await _place(bridge, candidates[winner])
        detail = " ".join(f"{name}={scores[name]}" for name in ("parent", "model", "critic") if name in scores)
        await bridge.log(f"{phase.value} kept {winner} {detail}")
        return Outcome(
            final_message=f"{solved.final_message}\nBranch scores: {detail}. Kept {winner}.",
            error=solved.error,
        )


HARNESS = Gen2Fusion()


def _low(clock: Clock) -> bool:
    remaining = clock.remaining()
    return remaining is not None and remaining < _STOP_MARGIN_SEC


def _sealed(solved: Outcome, note: str) -> Outcome:
    return Outcome(final_message=f"{solved.final_message}\n{note}", error=solved.error)


async def _read(bridge: Bridge, paths: tuple[str, ...]) -> dict[str, bytes]:
    found: dict[str, bytes] = {}
    for path in paths:
        data = await bridge.read_file(path)
        if data is not None:
            found[path] = data
    return found


async def _place(bridge: Bridge, files: Mapping[str, bytes]) -> None:
    for path, data in files.items():
        if await bridge.read_file(path) == data:
            continue
        await bridge.write_file(path, data)


async def _record(
    bridge: Bridge,
    spec: TaskSpec,
    candidates: Mapping[str, Mapping[str, bytes]],
    winner: str,
) -> None:
    ok = await _repo(bridge)
    ok = ok and await _snapshot(bridge, spec.paths, "parent")
    if ok and "model" in candidates:
        ok = await _advance(bridge, spec.paths, candidates["model"], "model")
    if ok and "critic" in candidates:
        ok = await _ok(bridge, "git checkout parent") and await _ok(bridge, "git checkout -B critic")
        if ok:
            await _place(bridge, candidates["critic"])
            ok = await _commit(bridge, spec.paths, "critic")
    if ok:
        await _ok(bridge, f"git checkout {shlex.quote(winner)}")


async def _repo(bridge: Bridge) -> bool:
    if not await _ok(bridge, "git init -b search"):
        return False
    commands = (
        "git config --local user.email gen2@ple-arena.local",
        "git config --local user.name gen2_fusion",
        "git config --local commit.gpgsign false",
    )
    for command in commands:
        if not await _ok(bridge, command):
            return False
    return True


async def _snapshot(bridge: Bridge, paths: tuple[str, ...], branch: str) -> bool:
    if not await _commit(bridge, paths, branch):
        return False
    return await _ok(bridge, f"git branch {shlex.quote(branch)}")


async def _advance(
    bridge: Bridge,
    paths: tuple[str, ...],
    files: Mapping[str, bytes],
    branch: str,
) -> bool:
    await _place(bridge, files)
    return await _snapshot(bridge, paths, branch)


async def _commit(bridge: Bridge, paths: tuple[str, ...], message: str) -> bool:
    existing = [path for path in paths if await bridge.read_file(path) is not None]
    if existing:
        quoted = " ".join(shlex.quote(path) for path in existing)
        if not await _ok(bridge, f"git add -- {quoted}"):
            return False
    return await _ok(bridge, f"git commit -m {shlex.quote(message)} --allow-empty")


async def _ok(bridge: Bridge, command: str) -> bool:
    result = await bridge.exec(command, timeout_sec=60)
    return result.exit_code == 0 and not result.timed_out
