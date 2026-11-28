"""Monotonic checkpoint reducer."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

_OBJECTIVE = re.compile(r"objective\s*[:=]\s*([+-]?\d+(?:\.\d+)?)")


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
    updated = memory
    decision = Decision.HOLD
    if g != 1 and memory.best is not None:
        updated, decision = _reject(memory), Decision.REJECT
    elif g == 1 and objective is not None:
        snapshot = Snapshot(objective=objective, files=tuple(sorted(files)))
        best = memory.best
        if memory.sealed is None:
            updated = Memory(snapshot, snapshot, memory.accepts, memory.rejects)
            decision = Decision.SEAL
        elif best is not None and objective > best.objective:
            updated = Memory(memory.sealed, snapshot, memory.accepts + 1, memory.rejects)
            decision = Decision.ACCEPT
        elif best is not None and objective < best.objective:
            updated, decision = _reject(memory), Decision.REJECT
    return updated, decision


def objective_of(files: dict[str, bytes | None]) -> float | None:
    found: float | None = None
    for path in sorted(files):
        data = files[path]
        if data is None:
            continue
        text = data.decode("latin-1")
        for match in _OBJECTIVE.finditer(text):
            found = float(match.group(1))
    return found


def _reject(memory: Memory) -> Memory:
    return Memory(memory.sealed, memory.best, memory.accepts, memory.rejects + 1)
