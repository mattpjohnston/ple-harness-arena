from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from ple_arena.arena.score import close_harnesses
from ple_arena.arena.types import Ballot, Cell, HarnessScore, JudgeVote, PanelVerdict

RUBRIC = (
    "Compare the harnesses on the work they finished. "
    "Prefer more sealed tasks, then a higher mean objective, then a lower estimated cost. "
    "Vote for one harness and give a short rationale."
)


class Judge(Protocol):
    name: str

    async def vote(self, case: str) -> Ballot:
        """Pick one harness named in the case."""
        ...


def build_case(scores: Sequence[HarnessScore], cells: Sequence[Cell]) -> str:
    parts = [RUBRIC, ""]
    for score in scores:
        parts.append(
            f"## {score.harness}\n"
            f"quality={score.quality:.4f} mean_cost={score.mean_cost:.4f} "
            f"sealed={score.sealed_count}/{score.task_count} mean_objective={score.mean_objective:.4f}"
        )
        for cell in cells:
            if cell.harness != score.harness:
                continue
            parts.append(
                f"- {cell.task_id}: sealed={cell.sealed} objective={cell.objective} "
                f"turns={cell.turns} tool_calls={cell.tool_calls} cost={cell.cost}\n"
                f"  final: {cell.final_message}\n"
                f"  transcript: {cell.transcript}"
            )
            if cell.error is not None:
                parts.append(f"  error: {cell.error}")
    return "\n".join(parts)


def pick_winner(close: Sequence[HarnessScore], votes: Sequence[JudgeVote]) -> str:
    counts = _counts(close, votes)
    best = max(counts.values())
    leaders = [score for score in close if counts[score.harness] == best]
    leaders.sort(key=lambda score: (-score.quality, score.mean_cost, score.harness))
    return leaders[0].harness


def _counts(close: Sequence[HarnessScore], votes: Sequence[JudgeVote]) -> dict[str, int]:
    counts = {score.harness: 0 for score in close}
    for vote in votes:
        if vote.harness in counts:
            counts[vote.harness] += 1
    return counts


def _vote_gap(close: Sequence[HarnessScore], votes: Sequence[JudgeVote]) -> int:
    ordered = sorted(_counts(close, votes).values(), reverse=True)
    if not ordered:
        return 0
    second = ordered[1] if len(ordered) > 1 else 0
    return ordered[0] - second


async def collect_votes(
    scores: Sequence[HarnessScore],
    cells: Sequence[Cell],
    judges: Sequence[Judge],
    margin: float,
) -> PanelVerdict:
    close = close_harnesses(scores, margin)
    names = tuple(score.harness for score in close)
    if len(close) < 2 or not judges:
        return PanelVerdict(margin=margin, close=names, winner=None, votes=(), ran=False)
    case = build_case(close, cells)
    votes: list[JudgeVote] = []
    for judge in judges:
        ballot = await judge.vote(case)
        votes.append(JudgeVote(judge=judge.name, harness=ballot.harness, rationale=ballot.rationale))
    gap = _vote_gap(close, votes)
    winner = None if gap < margin else pick_winner(close, votes)
    return PanelVerdict(
        margin=margin,
        close=names,
        winner=winner,
        votes=tuple(votes),
        ran=True,
        winning_margin=gap,
    )
