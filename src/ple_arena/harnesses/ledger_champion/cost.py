"""Stall stop and the history floor. Neither one reads the objective parser."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ple_arena.harnesses.ledger_champion.checkpoint import Decision, Memory
from ple_arena.harnesses.ledger_champion.gates import GateReport

QUIET_LIMIT = 4
HISTORY_TAIL = 8


@dataclass(frozen=True)
class Stall:
    quiet: int = 0


def advance_stall(stall: Stall, decision: Decision, *, has_best: bool) -> tuple[Stall, bool]:
    if not has_best:
        return Stall(0), False
    if decision is Decision.SEAL or decision is Decision.ACCEPT:
        return Stall(0), False
    quiet = stall.quiet + 1
    return Stall(quiet), quiet >= QUIET_LIMIT


@dataclass(frozen=True)
class HistoryFloor:
    instruction: str
    ledger_text: str
    objective_state: str
    best_objective: str
    gate_text: str
    notice: str


def initial_floor(instruction: str, ledger_text: str) -> HistoryFloor:
    return HistoryFloor(
        instruction=instruction,
        ledger_text=ledger_text,
        objective_state="unsealed",
        best_objective="none",
        gate_text="none",
        notice="",
    )


def floor_from(
    instruction: str,
    ledger_text: str,
    memory: Memory,
    report: GateReport,
    notice: str,
) -> HistoryFloor:
    state = "unsealed" if memory.sealed is None else f"sealed objective={memory.sealed.objective:g}"
    best = "none" if memory.best is None else f"{memory.best.objective:g}"
    return HistoryFloor(instruction, ledger_text, state, best, gate_text(report), notice)


def next_notice(previous: str, decision: Decision, *, refused: bool) -> str:
    if decision is Decision.SEAL or decision is Decision.ACCEPT:
        base = ""
    elif decision is Decision.REJECT:
        base = "rollback"
    else:
        base = previous
    if not refused:
        return base
    if base:
        return f"{base}\nrefused done"
    return "refused done"


def gate_text(report: GateReport) -> str:
    parts = [f"g={report.g}"]
    for item in report.verdicts:
        if item.passed:
            parts.append(f"{item.name}=pass")
        else:
            parts.append(f"{item.name}=fail {item.detail}")
    return "gates " + " ".join(parts)


def render_floor(floor: HistoryFloor) -> str:
    lines = [
        floor.instruction.rstrip(),
        "",
        floor.ledger_text,
        floor.objective_state,
        f"best objective={floor.best_objective}",
        floor.gate_text,
    ]
    if floor.notice:
        lines.append(floor.notice)
    return "\n".join(lines)


def context_for_model(
    system: dict[str, Any],
    floor: HistoryFloor,
    dialogue: list[dict[str, Any]],
    tail: int = HISTORY_TAIL,
) -> list[dict[str, Any]]:
    kept = dialogue[-tail:] if tail else []
    return [system, {"role": "user", "content": render_floor(floor)}, *kept]
