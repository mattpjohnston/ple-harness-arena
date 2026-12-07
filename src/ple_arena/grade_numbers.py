from __future__ import annotations

import math


def finite_float(value: object) -> float | None:
    """A finite float from a JSON number, or None when the value is not one."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        converted = float(value)
    except OverflowError:
        return None
    if not math.isfinite(converted):
        return None
    return converted
