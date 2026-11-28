"""Baseline deliverables, sealed before a later loop can discard them.

A complete set that passes the format check is the baseline. The deadline is
1.5 hours, or the task budget when that is shorter. A write that fails the
format check after a file has passed is replaced with the saved bytes.
"""

from __future__ import annotations

import json
from pathlib import Path

from ple_arena.harnesses.grok_hybrid.ple_diag.deliverable import is_draft_placeholder
from ple_arena.harnesses.grok_hybrid.runtime import write_chunked
from ple_arena.interface import Bridge, Clock

BASELINE_DEADLINE_SEC = 5400.0
_CROSS_CHECK_DRAFT = b"Cross-check draft"
_CROSS_CHECK_CSV = b"name,status,symbolic,numerical,units,tolerance_rel,tolerance_abs,figure,explanation"


class BaselineCheckpoint:
    def __init__(self, paths: tuple[str, ...], deadline_sec: float) -> None:
        self.paths: list[str] = list(dict.fromkeys(paths))
        self.deadline_sec = deadline_sec
        self.saved: dict[str, bytes] = {}
        self.prompted = False

    def sealed(self) -> bool:
        return bool(self.paths) and all(path in self.saved for path in self.paths)

    def optimisation_blocked(self, elapsed: float) -> bool:
        """True once the deadline has passed and a complete baseline is not sealed."""
        return elapsed >= self.deadline_sec and not self.sealed()

    def register(self, path: str) -> None:
        if path and path not in self.paths:
            self.paths.append(path)

    def commit(self, path: str, data: bytes) -> bytes:
        """Bytes to write. A failing overwrite of a saved file returns the saved bytes."""
        if _sealable(path, data):
            self.register(path)
            self.saved[path] = data
            return data
        held = self.saved.get(path)
        if held is None:
            return data
        return held


def baseline_deadline(clock: Clock, timeout_sec: int | None) -> float:
    remaining = clock.remaining()
    elapsed = clock.elapsed()
    fallback = float(timeout_sec if timeout_sec is not None else 21600)
    budget = elapsed + remaining if remaining is not None else fallback
    return min(BASELINE_DEADLINE_SEC, max(budget, 0.0))


async def capture_existing(bridge: Bridge, checkpoint: BaselineCheckpoint) -> None:
    for path in checkpoint.paths:
        data = await bridge.read_file(path)
        if data is not None:
            checkpoint.commit(path, data)


async def write_guarded(
    bridge: Bridge,
    checkpoint: BaselineCheckpoint,
    path: str,
    data: bytes,
    limit: int,
) -> bool:
    return await write_chunked(bridge, path, checkpoint.commit(path, data), limit)


async def restore_baseline(bridge: Bridge, checkpoint: BaselineCheckpoint, limit: int) -> None:
    for path, data in checkpoint.saved.items():
        current = await bridge.read_file(path)
        if current is not None and _sealable(path, current):
            continue
        await write_chunked(bridge, path, data, limit)


def _sealable(path: str, data: bytes) -> bool:
    if not _passes(path, data) or is_draft_placeholder(Path(path).suffix, data):
        return False
    if _CROSS_CHECK_DRAFT in data or data.strip() == _CROSS_CHECK_CSV:
        return False
    return not (path.lower().endswith(".json") and _json_status_draft(data))


def _passes(path: str, data: bytes) -> bool:
    # Imported here. gate imports this module while it is still loading.
    from ple_arena.harnesses.grok_hybrid.gate import _deliverable_report  # noqa: PLC0415

    return _deliverable_report(path, data).ok


def _json_status_draft(data: bytes) -> bool:
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return False
    return isinstance(parsed, dict) and parsed.get("status") == "draft"
