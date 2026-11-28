from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ple_arena.interface import TaskMessage


@dataclass(frozen=True)
class CostRates:
    per_turn: float = 1.0
    per_tool_call: float = 1.0

    def __post_init__(self) -> None:
        if self.per_turn < 0 or self.per_tool_call < 0:
            raise ValueError("unit costs must be zero or positive")

    def estimate(self, turns: int, tool_calls: int) -> float:
        return turns * self.per_turn + tool_calls * self.per_tool_call


@dataclass(frozen=True)
class TaskGrade:
    sealed: bool
    objective: float


@dataclass(frozen=True)
class ArenaTask:
    """One suite task. grade sees the scratch directory the harness wrote into."""

    id: str
    message: TaskMessage
    grade: Callable[[Path], TaskGrade]


@dataclass(frozen=True)
class Cell:
    harness: str
    task_id: str
    sealed: bool
    objective: float
    tool_calls: int
    turns: int
    cost: float
    final_message: str
    error: str | None
    transcript: str


@dataclass(frozen=True)
class HarnessScore:
    harness: str
    sealed_count: int
    task_count: int
    mean_objective: float
    quality: float
    mean_cost: float
    on_frontier: bool


@dataclass(frozen=True)
class Ballot:
    harness: str
    rationale: str


@dataclass(frozen=True)
class JudgeVote:
    judge: str
    harness: str
    rationale: str


@dataclass(frozen=True)
class PanelVerdict:
    margin: float
    close: tuple[str, ...]
    winner: str | None
    votes: tuple[JudgeVote, ...]
    ran: bool
    winning_margin: int | None = None


@dataclass(frozen=True)
class ArenaReport:
    cells: tuple[Cell, ...]
    scores: tuple[HarnessScore, ...]
    frontier: tuple[str, ...]
    panel: PanelVerdict
