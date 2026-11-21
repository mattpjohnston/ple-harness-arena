"""Task clock that runs `time_scale` times faster than the wall clock."""

from __future__ import annotations

import asyncio
import time


class ScaledClock:
    """One wall second counts as `time_scale` task seconds.

    `sleep(seconds)` waits `seconds / time_scale` on the wall clock. Harness
    code reads time only through this object, the same way it would read `FakeClock`.
    """

    def __init__(self, budget_sec: float | None, time_scale: float) -> None:
        if time_scale <= 0:
            msg = "time_scale must be positive"
            raise ValueError(msg)
        self._budget = budget_sec
        self._scale = time_scale
        self._start = time.monotonic()

    def elapsed(self) -> float:
        return (time.monotonic() - self._start) * self._scale

    def remaining(self) -> float | None:
        if self._budget is None:
            return None
        return max(0.0, self._budget - self.elapsed())

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds) / self._scale)
