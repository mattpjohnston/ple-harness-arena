"""Residual trend and a CFL-style time-step bound.

The residual series passes when it has at least two samples, the last sample
is less than or equal to the first, and the series is not strictly increasing.
The CFL check runs when dt, dx, and speed are present. It passes when
abs(speed) * dt / dx is less than or equal to cfl_limit (default 1).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .report import Finding, Report


@dataclass(frozen=True)
class StabilityLimits:
    cfl_limit: float = 1.0
    require_cfl: bool = False


@dataclass(frozen=True)
class StabilitySpec:
    residuals: tuple[float, ...]
    dt: float | None
    dx: float | None
    speed: float | None
    cfl_limit: float


def parse_stability_limits(data: object) -> StabilityLimits:
    if not isinstance(data, dict):
        msg = "stability spec must be an object"
        raise ValueError(msg)
    limit = _optional(data.get("cfl_limit", 1.0), "cfl_limit")
    require_cfl = any(data.get(key) is not None for key in ("dt", "dx", "speed"))
    return StabilityLimits(cfl_limit=1.0 if limit is None else limit, require_cfl=require_cfl)


def check_stability_data(data: object, *, limits: StabilityLimits | None = None) -> Report:
    try:
        spec = _parse_spec(data, cfl_limit_override=None if limits is None else limits.cfl_limit)
    except ValueError as exc:
        return Report.from_findings((Finding("spec", False, str(exc)),))
    findings = [_trend(spec.residuals)]
    cfl = _cfl(spec, require_cfl=False if limits is None else limits.require_cfl)
    if cfl is not None:
        findings.append(cfl)
    return Report.from_findings(findings)


def _parse_spec(data: object, *, cfl_limit_override: float | None = None) -> StabilitySpec:
    if not isinstance(data, dict):
        msg = "stability spec must be an object"
        raise ValueError(msg)
    present = [data.get("dt"), data.get("dx"), data.get("speed")]
    if any(value is not None for value in present) and any(value is None for value in present):
        msg = "dt, dx, and speed must be supplied together"
        raise ValueError(msg)
    if cfl_limit_override is None:
        limit = _optional(data.get("cfl_limit", 1.0), "cfl_limit")
        cfl_limit = 1.0 if limit is None else limit
    else:
        cfl_limit = cfl_limit_override
    return StabilitySpec(
        residuals=_residuals(data.get("residuals")),
        dt=_optional(data.get("dt"), "dt"),
        dx=_optional(data.get("dx"), "dx"),
        speed=_optional(data.get("speed"), "speed"),
        cfl_limit=cfl_limit,
    )


def _residuals(raw: object) -> tuple[float, ...]:
    if not isinstance(raw, list) or len(raw) < 2:
        msg = "residuals must be a list of at least two numbers"
        raise ValueError(msg)
    return tuple(_finite(item, "residual") for item in raw)


def _optional(raw: object, label: str) -> float | None:
    if raw is None:
        return None
    return _finite(raw, label)


def _finite(raw: object, label: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        msg = f"{label} must be a number"
        raise ValueError(msg)
    value = float(raw)
    if not math.isfinite(value):
        msg = f"{label} must be finite"
        raise ValueError(msg)
    return value


def _trend(residuals: tuple[float, ...]) -> Finding:
    rising = all(residuals[index] < residuals[index + 1] for index in range(len(residuals) - 1))
    diverged = residuals[-1] > residuals[0] or rising
    detail = f"first {residuals[0]:.6g} last {residuals[-1]:.6g}"
    return Finding("residual_trend", not diverged, detail)


def _cfl(spec: StabilitySpec, *, require_cfl: bool = False) -> Finding | None:
    if spec.dt is None or spec.dx is None or spec.speed is None:
        if require_cfl:
            return Finding("cfl", False, "dt, dx, and speed are required")
        return None
    if spec.dt < 0 or spec.dx <= 0:
        return Finding("cfl", False, "dt must be non-negative and dx must be positive")
    value = abs(spec.speed) * spec.dt / spec.dx
    return Finding("cfl", value <= spec.cfl_limit, f"cfl {value:.6g} limit {spec.cfl_limit:.6g}")
