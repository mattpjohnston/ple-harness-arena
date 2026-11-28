"""Monotonic checkpoint reducer."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from ple_arena.harnesses.constraint_ledger.gates import file_text

_OBJECTIVE = re.compile(r"objective\s*[:=]\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)")


@dataclass(frozen=True)
class Snapshot:
    objective: float
    files: tuple[tuple[str, bytes], ...]


@dataclass(frozen=True)
class Memory:
    sealed: Snapshot | None
    best: Snapshot | None
    accepts: int
    rejects: int


class Decision(Enum):
    SEAL = "seal"
    ACCEPT = "accept"
    REJECT = "reject"
    HOLD = "hold"


def step(
    memory: Memory,
    *,
    g: int,
    objective: float | None,
    files: tuple[tuple[str, bytes], ...],
) -> tuple[Memory, Decision]:
    ordered = tuple(sorted(files))
    best = memory.best
    updated = memory
    decision = Decision.HOLD
    if g == 1 and memory.sealed is None:
        snapshot = Snapshot(0.0 if objective is None else objective, ordered)
        updated = Memory(snapshot, snapshot, memory.accepts, memory.rejects)
        decision = Decision.SEAL
    elif best is not None and _regresses(best, g, objective, ordered):
        updated, decision = _reject(memory), Decision.REJECT
    elif best is not None and objective is not None and objective > best.objective:
        snapshot = Snapshot(objective, ordered)
        updated = Memory(memory.sealed, snapshot, memory.accepts + 1, memory.rejects)
        decision = Decision.ACCEPT
    return updated, decision


def objective_of(files: dict[str, bytes | None]) -> float | None:
    found: float | None = None
    for path in sorted(files):
        data = files[path]
        if not data:
            continue
        for match in _OBJECTIVE.finditer(file_text(path, data)):
            found = float(match.group(1))
    return found


def _regresses(
    best: Snapshot,
    g: int,
    objective: float | None,
    files: tuple[tuple[str, bytes], ...],
) -> bool:
    if g != 1 or objective is None:
        return True
    if objective < best.objective:
        return True
    return objective == best.objective and files != best.files


def _reject(memory: Memory) -> Memory:
    return Memory(memory.sealed, memory.best, memory.accepts, memory.rejects + 1)
