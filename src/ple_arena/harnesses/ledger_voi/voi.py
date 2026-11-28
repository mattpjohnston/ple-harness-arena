"""Marginal objective gain over the recent window of kept snapshots."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class VoiSample:
    """Kept objective after one turn, and how many tool calls that turn made."""

    objective: float | None
    tool_calls: int


def marginal_gain(samples: Sequence[VoiSample], window: int) -> float | None:
    """Change in kept objective per tool call after the window's first sample.

    None when the window has fewer than two objectives or no tool calls to price.
    """
    if window < 2:
        return None
    recent = tuple(samples[-window:])
    if len(recent) < 2:
        return None
    start = recent[0].objective
    end = recent[-1].objective
    calls = sum(sample.tool_calls for sample in recent[1:])
    if calls <= 0 or start is None or end is None:
        return None
    return (end - start) / calls
