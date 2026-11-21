from __future__ import annotations

import json
from typing import Any

from ple_arena.harnesses.self_critic.protocol import (
    STALL_CRITIQUE_CAP,
    Critique,
    ReviewedVersion,
    critic_user,
    critique_reserve_seconds,
    parse_critique,
    parse_deliverable_paths,
    parse_worker_files,
    pick_best,
    register_document,
    register_path,
    summarise,
    worker_brief,
    worker_fix,
)
from ple_arena.interface import Bridge, Clock, ModelClient, ModelReply, Outcome, TaskMessage

WORKER_SYSTEM = """Role: worker
Reply with one JSON object and nothing else.
{"files": [{"path": "/absolute/path", "content": "full file text"}]}
Return every deliverable path with its full contents."""

CRITIC_SYSTEM = """Role: critic
You start from a fresh session. The user message is the task instruction and the current deliverable files.
List every hard constraint the instruction implies and check each one against those files.
Reply with one JSON object and nothing else.
{"constraints": [{"id": "id", "statement": "constraint", "hard": true}],
 "defects": [{"constraint_id": "id", "path": "/absolute/path", "detail": "what is wrong"}]}
A hard constraint is one the instruction requires. If it holds, leave it out of defects.
If none fail, defects is an empty array."""

PLACEHOLDER = b"draft: worker returned no content for this deliverable\n"


class SelfCriticHarness:
    name = "self_critic"

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        paths = parse_deliverable_paths(task.instruction, task.workdir)
        register = register_path(task.workdir)
        reserve = critique_reserve_seconds(clock.remaining())
        await _worker_pass(model, bridge, _draft_messages(task.instruction, paths), task.workdir)
        await _fill_missing(bridge, paths)

        untimed = clock.remaining() is None
        critiques: list[Critique] = []
        versions: list[ReviewedVersion] = []
        stop = "stall"
        index = 0
        stalled_rounds = 0
        while True:
            if _out_of_time(clock, reserve):
                stop = "time"
                break
            index += 1
            current = await _read_files(bridge, paths)
            elapsed = clock.elapsed()
            reply = await _complete(model, bridge, _critic_messages(task.instruction, current))
            stalled_rounds = 0 if clock.elapsed() != elapsed else stalled_rounds + 1
            critique = parse_critique(reply.content)
            hard_defects = critique.hard_defect_count()
            critiques.append(critique)
            versions.append(ReviewedVersion(index=index, files=current, hard_defects=hard_defects))
            if hard_defects == 0:
                stop = "passed"
                break
            if _out_of_time(clock, reserve):
                stop = "time"
                break
            if stalled_rounds >= STALL_CRITIQUE_CAP or (untimed and index >= STALL_CRITIQUE_CAP):
                break
            await _worker_pass(
                model,
                bridge,
                _fix_messages(task.instruction, paths, critique, current),
                task.workdir,
            )

        best = pick_best(versions)
        if best is not None:
            await _write_files(bridge, best.files)
        document = json.dumps(register_document(critiques, best, stop), indent=2).encode() + b"\n"
        await bridge.write_file(register, document)
        return Outcome(final_message=summarise(stop, best, paths, register))


HARNESS = SelfCriticHarness()


def _draft_messages(instruction: str, paths: tuple[str, ...]) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": WORKER_SYSTEM},
        {"role": "user", "content": worker_brief(instruction, paths)},
    ]


def _fix_messages(
    instruction: str,
    paths: tuple[str, ...],
    critique: Critique,
    files: tuple[tuple[str, bytes], ...],
) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": WORKER_SYSTEM},
        {"role": "user", "content": worker_brief(instruction, paths) + "\n\n" + worker_fix(critique, files)},
    ]


def _critic_messages(instruction: str, files: tuple[tuple[str, bytes], ...]) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": CRITIC_SYSTEM},
        {"role": "user", "content": critic_user(instruction, files)},
    ]


def _out_of_time(clock: Clock, reserve: float) -> bool:
    remaining = clock.remaining()
    return remaining is not None and remaining < reserve


async def _complete(model: ModelClient, bridge: Bridge, messages: list[dict[str, Any]]) -> ModelReply:
    reply = await model.complete(messages)
    await bridge.usage(reply.model, reply.input_tokens, reply.output_tokens, reply.cache_read_tokens)
    return reply


async def _worker_pass(
    model: ModelClient,
    bridge: Bridge,
    messages: list[dict[str, Any]],
    workdir: str,
) -> None:
    reply = await _complete(model, bridge, messages)
    await _write_files(bridge, parse_worker_files(reply.content, workdir))


async def _fill_missing(bridge: Bridge, paths: tuple[str, ...]) -> None:
    for path in paths:
        if await bridge.read_file(path) is None:
            await bridge.write_file(path, PLACEHOLDER)


async def _read_files(bridge: Bridge, paths: tuple[str, ...]) -> tuple[tuple[str, bytes], ...]:
    loaded: list[tuple[str, bytes]] = []
    for path in paths:
        data = await bridge.read_file(path)
        loaded.append((path, b"" if data is None else data))
    return tuple(loaded)


async def _write_files(bridge: Bridge, files: tuple[tuple[str, bytes], ...]) -> None:
    for path, data in files:
        await bridge.write_file(path, data)
