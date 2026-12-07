from __future__ import annotations

import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ple_arena.arena.judge import Judge, collect_votes
from ple_arena.arena.score import summarize
from ple_arena.arena.types import ArenaReport, ArenaTask, Cell, CostRates, PanelVerdict
from ple_arena.interface import Harness, ModelClient, ModelReply
from ple_arena.testing import FakeClock, LocalBridge

ModelFactory = Callable[[str, str], ModelClient]


class CountingModel:
    def __init__(self, inner: ModelClient) -> None:
        self._inner = inner
        self.turns = 0
        self.tool_calls = 0
        self._lines: list[str] = []

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> ModelReply:
        reply = await self._inner.complete(messages, tools, **options)
        self.turns += 1
        call_count = len(reply.tool_calls)
        self.tool_calls += call_count
        self._lines.append(f"turn {self.turns}: tools={call_count} content={reply.content or ''}")
        return reply

    def transcript(self) -> str:
        return "\n".join(self._lines)


def _check_inputs(harnesses: Sequence[Harness], tasks: Sequence[ArenaTask], margin: float) -> None:
    if margin < 0:
        raise ValueError("judge_margin must be zero or positive")
    names = [harness.name for harness in harnesses]
    if len(names) != len(set(names)):
        raise ValueError("harness names must be unique")
    task_ids = [task.id for task in tasks]
    if len(task_ids) != len(set(task_ids)):
        raise ValueError("task ids must be unique")


async def _run_cell(
    harness: Harness,
    task: ArenaTask,
    model_factory: ModelFactory,
    costs: CostRates,
) -> Cell:
    with tempfile.TemporaryDirectory(prefix="ple-arena-") as scratch:
        workdir = Path(scratch)
        timeout = task.message.limits.agent_timeout_sec
        bridge = LocalBridge(workdir, task.message)
        clock = FakeClock(None if timeout is None else float(timeout))
        counted = CountingModel(model_factory(harness.name, task.id))
        outcome = await harness.run(task.message, bridge, counted, clock)
        graded = task.grade(workdir)
        return Cell(
            harness=harness.name,
            task_id=task.id,
            sealed=graded.sealed,
            objective=graded.objective,
            tool_calls=counted.tool_calls,
            turns=counted.turns,
            cost=costs.estimate(counted.turns, counted.tool_calls),
            final_message=outcome.final_message,
            error=outcome.error,
            transcript=counted.transcript(),
        )


async def run_arena(
    harnesses: Sequence[Harness],
    tasks: Sequence[ArenaTask],
    model_factory: ModelFactory,
    *,
    costs: CostRates | None = None,
    judges: Sequence[Judge] = (),
    judge_margin: float = 0.0,
) -> ArenaReport:
    rates = costs if costs is not None else CostRates()
    _check_inputs(harnesses, tasks, judge_margin)
    cells: list[Cell] = []
    for harness in harnesses:
        for task in tasks:
            cells.append(await _run_cell(harness, task, model_factory, rates))
    scores = summarize(cells)
    if scores:
        panel = await collect_votes(scores, cells, judges, judge_margin)
    else:
        panel = PanelVerdict(margin=judge_margin, close=(), winner=None, votes=(), ran=False)
    frontier = tuple(row.harness for row in scores if row.on_frontier)
    return ArenaReport(cells=tuple(cells), scores=scores, frontier=frontier, panel=panel)
