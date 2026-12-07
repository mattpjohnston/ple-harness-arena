from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from ple_arena.arena.types import Cell, HarnessScore

_FLOAT_TOLERANCE = 1e-9


def summarize(cells: Sequence[Cell]) -> tuple[HarnessScore, ...]:
    grouped: dict[str, list[Cell]] = {}
    for cell in cells:
        grouped.setdefault(cell.harness, []).append(cell)
    rows: list[HarnessScore] = []
    for name, group in grouped.items():
        task_count = len(group)
        sealed_count = sum(1 for cell in group if cell.sealed)
        mean_objective = sum(cell.objective for cell in group) / task_count
        mean_cost = sum(cell.cost for cell in group) / task_count
        rows.append(
            HarnessScore(
                harness=name,
                sealed_count=sealed_count,
                task_count=task_count,
                mean_objective=mean_objective,
                quality=sealed_count / task_count + mean_objective,
                mean_cost=mean_cost,
                on_frontier=False,
            )
        )
    ranked = sorted(rows, key=lambda row: (-row.quality, row.mean_cost, row.harness))
    return tuple(
        replace(
            row,
            on_frontier=not any(dominates(other, row) for other in ranked if other.harness != row.harness),
        )
        for row in ranked
    )


def dominates(better: HarnessScore, worse: HarnessScore) -> bool:
    as_good = better.quality >= worse.quality and better.mean_cost <= worse.mean_cost
    strictly = better.quality > worse.quality or better.mean_cost < worse.mean_cost
    return as_good and strictly


def close_harnesses(scores: Sequence[HarnessScore], margin: float) -> tuple[HarnessScore, ...]:
    if margin < 0:
        raise ValueError("judge_margin must be zero or positive")
    if not scores:
        return ()
    best = max(score.quality for score in scores)
    close = [score for score in scores if score.quality + margin >= best - _FLOAT_TOLERANCE]
    close.sort(key=lambda score: (-score.quality, score.mean_cost, score.harness))
    return tuple(close)
