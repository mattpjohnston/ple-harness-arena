from __future__ import annotations

from typing import Any

from ple_arena.harnesses.tree_search.score import score_deliverables
from ple_arena.harnesses.tree_search.spec import TaskSpec, draft_content, parse_model_files, parse_task
from ple_arena.harnesses.tree_search.store import Store, open_store
from ple_arena.interface import Bridge, Clock, ModelClient, ModelReply, Outcome, TaskMessage

APPROACHES = (
    "conservative, stay inside every stated limit with margin",
    "tight, meet every stated limit with the smallest margin you can show",
)
STOP_MARGIN_SEC = 120.0


class TreeSearch:
    name = "tree_search"

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        spec = parse_task(task.instruction, task.workdir)
        try:
            return await self._search(task, bridge, model, clock, spec)
        except (OSError, RuntimeError, ValueError) as exc:
            detail = str(exc)
            try:
                await _ensure_files(bridge, task, spec)
            except OSError as restore_error:
                detail = f"{detail}; restoring deliverables failed: {restore_error}"
            return Outcome(
                final_message=f"Stopped after an error with deliverables left in {task.workdir}: {detail}",
                error=detail,
            )

    async def _search(
        self,
        task: TaskMessage,
        bridge: Bridge,
        model: ModelClient,
        clock: Clock,
        spec: TaskSpec,
    ) -> Outcome:
        await _write_files(bridge, task, {path: draft_content(path) for path in spec.deliverables})
        await bridge.log(f"first_valid_deliverable_sec {clock.elapsed():.3f}")
        store = await open_store(bridge, task.workdir, spec.deliverables)
        await store.save("draft")
        scores: list[tuple[str, float]] = [("draft", await _score(bridge, task, spec))]
        for index, approach in enumerate(APPROACHES, start=1):
            if _out_of_time(clock):
                break
            reply = await model.complete(_messages(task, spec, approach, index))
            await _report_usage(bridge, reply)
            await store.checkout("draft")
            overlay = parse_model_files(reply.content, spec.deliverables)
            if overlay:
                await _write_files(bridge, task, overlay)
            branch = f"candidate-{index}"
            await store.save(branch)
            value = await _score(bridge, task, spec)
            scores.append((branch, value))
            await bridge.log(f"{branch} {value:.2f}")
        winner = _best(scores)
        await store.checkout(winner)
        for name, _value in scores:
            if name != winner:
                await store.prune(name)
        await _ensure_files(bridge, task, spec)
        return Outcome(final_message=_describe(task, store, winner, scores, spec))


def _messages(task: TaskMessage, spec: TaskSpec, approach: str, index: int) -> list[dict[str, Any]]:
    paths = ", ".join(spec.deliverables)
    schema = (
        '{"files": {"<relative path>": "<file text>"}}. '
        "Put quantities and equilibrium in a JSON deliverable. "
        "quantities is a list of objects with name, value and unit. "
        "equilibrium maps each axis to a list of numbers that sum to zero."
    )
    return [
        {
            "role": "system",
            "content": "You write engineering deliverables. Return one JSON object and no other text.",
        },
        {
            "role": "user",
            "content": (
                f"Approach {index}: {approach}\n"
                f"Deliverable paths: {paths}\n"
                f"Task:\n{task.instruction}\n"
                f"Reply schema: {schema}"
            ),
        },
    ]


def _out_of_time(clock: Clock) -> bool:
    remaining = clock.remaining()
    return remaining is not None and remaining < STOP_MARGIN_SEC


def _best(scores: list[tuple[str, float]]) -> str:
    winner, best = scores[0]
    for name, value in scores[1:]:
        if value > best:
            winner, best = name, value
    return winner


async def _score(bridge: Bridge, task: TaskMessage, spec: TaskSpec) -> float:
    files = await _read_files(bridge, task, spec.deliverables)
    return score_deliverables(spec, files).value


async def _report_usage(bridge: Bridge, reply: ModelReply) -> None:
    await bridge.usage(reply.model, reply.input_tokens, reply.output_tokens, reply.cache_read_tokens)


async def _read_files(bridge: Bridge, task: TaskMessage, paths: tuple[str, ...]) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for path in paths:
        data = await bridge.read_file(_in_workdir(task.workdir, path))
        if data is not None:
            files[path] = data
    return files


async def _write_files(bridge: Bridge, task: TaskMessage, files: dict[str, bytes]) -> None:
    for path, data in files.items():
        if not await bridge.write_file(_in_workdir(task.workdir, path), data):
            msg = f"write failed: {path}"
            raise OSError(msg)


async def _ensure_files(bridge: Bridge, task: TaskMessage, spec: TaskSpec) -> None:
    for path in spec.deliverables:
        current = await bridge.read_file(_in_workdir(task.workdir, path))
        if current:
            continue
        await _write_files(bridge, task, {path: draft_content(path)})


def _describe(
    task: TaskMessage,
    store: Store,
    winner: str,
    scores: list[tuple[str, float]],
    spec: TaskSpec,
) -> str:
    pruned = [name for name, _value in scores if name != winner]
    score_text = ", ".join(f"{name} {value:.2f}" for name, value in scores)
    pruned_text = ", ".join(pruned) if pruned else "none"
    files = ", ".join(spec.deliverables)
    return (
        f"Kept branch {winner} checked out in {task.workdir}. "
        f"Store is {store.kind}. "
        f"Deliverables: {files}. "
        f"Scores: {score_text}. "
        f"Pruned: {pruned_text}."
    )


def _in_workdir(workdir: str, relative: str) -> str:
    return f"{workdir.rstrip('/')}/{relative}"
