from __future__ import annotations

import re
from dataclasses import dataclass

HARD_TURN_CAP = 8
UNUSED_TOOL_TURNS = 2
GAIN_WINDOW = 2
ABSOLUTE_GAIN_FLOOR = 0.01
RELATIVE_GAIN = 0.05
TOOL_RESULT_CHAR_CAP = 2000
BATCH_LIMIT = 8

_OBJECTIVE = re.compile(r"(?m)^OBJECTIVE\s+([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*$")


@dataclass(frozen=True)
class Seal:
    objective: float
    files: dict[str, bytes]


@dataclass(frozen=True)
class CostRecord:
    turns_used: int
    tool_bytes_forwarded: int
    input_tokens: int
    output_tokens: int

    def block(self) -> str:
        return (
            "ledger_adaptive_cost\n"
            f"turns_used={self.turns_used}\n"
            f"tool_bytes_forwarded={self.tool_bytes_forwarded}\n"
            f"input_tokens={self.input_tokens}\n"
            f"output_tokens={self.output_tokens}"
        )

    def as_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "tool_bytes_forwarded": self.tool_bytes_forwarded,
            "turns_used": self.turns_used,
        }


def marginal_stop(gains: list[float], best: float | None) -> bool:
    if best is None or len(gains) < GAIN_WINDOW:
        return False
    window = gains[-GAIN_WINDOW:]
    expected = sum(window) / len(window)
    scale = best if best > 0 else 0.0
    threshold = max(ABSOLUTE_GAIN_FLOOR, RELATIVE_GAIN * scale)
    if gains[-1] >= threshold:
        return False
    return expected < threshold


def clock_blocked(remaining: float | None, agent_timeout_sec: int | None) -> bool:
    if remaining is None:
        return False
    margin = 120.0 if agent_timeout_sec is None else min(120.0, max(1.0, 0.02 * agent_timeout_sec))
    return remaining < margin


def parse_objective(content: str | None) -> float | None:
    if not content:
        return None
    found = _OBJECTIVE.findall(content)
    if not found:
        return None
    return float(found[-1])
