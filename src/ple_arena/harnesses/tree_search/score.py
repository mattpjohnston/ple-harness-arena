from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from pathlib import Path

from ple_arena.harnesses.tree_search.spec import (
    Quantity,
    TaskSpec,
    canonical_unit,
    convert,
    values_close,
)

FILE_VALIDITY = "file validity"
UNITS = "units"
EQUILIBRIUM = "equilibrium"
CODE_LIMITS = "code limits"


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool


@dataclass(frozen=True)
class BranchScore:
    checks: tuple[Check, ...]

    @property
    def value(self) -> float:
        if not self.checks:
            return 0.0
        return sum(1 for check in self.checks if check.passed) / len(self.checks)

    @property
    def hard_constraints_met(self) -> bool:
        return bool(self.checks) and all(check.passed for check in self.checks)


def score_deliverables(spec: TaskSpec, files: dict[str, bytes]) -> BranchScore:
    quantities = _quantities(files)
    checks = (
        Check(FILE_VALIDITY, _files_valid(spec.deliverables, files)),
        Check(UNITS, _units_ok(spec, quantities)),
        Check(EQUILIBRIUM, _equilibrium_ok(files)),
        Check(CODE_LIMITS, _limits_ok(spec, quantities)),
    )
    return BranchScore(checks)


def _files_valid(paths: tuple[str, ...], files: dict[str, bytes]) -> bool:
    if not paths:
        return False
    return all(_one_file_valid(path, files.get(path)) for path in paths)


def _one_file_valid(path: str, data: bytes | None) -> bool:
    if data is None or len(data) == 0:
        return False
    try:
        return _body_valid(path, data)
    except (UnicodeDecodeError, json.JSONDecodeError, SyntaxError, ValueError):
        return False


def _body_valid(path: str, data: bytes) -> bool:
    suffix = Path(path).suffix.lower()
    valid = True
    if suffix == ".json":
        json.loads(data.decode("utf-8"))
    elif suffix == ".csv":
        valid = any(line.strip() for line in data.decode("utf-8").splitlines())
    elif suffix == ".py":
        ast.parse(data.decode("utf-8"))
    elif suffix == ".ifc":
        valid = data.lstrip().startswith(b"ISO-10303-21")
    elif suffix == ".pdf":
        valid = data.startswith(b"%PDF")
    elif suffix in {".docx", ".xlsx", ".pptx"}:
        valid = data.startswith(b"PK")
    else:
        data.decode("utf-8")
    return valid


def _quantities(files: dict[str, bytes]) -> tuple[Quantity, ...]:
    found: list[Quantity] = []
    for path, data in files.items():
        if Path(path).suffix.lower() != ".json":
            continue
        parsed = _load_json(data)
        if not isinstance(parsed, dict):
            continue
        raw = parsed.get("quantities")
        if not isinstance(raw, list):
            continue
        for item in raw:
            quantity = _quantity(item)
            if quantity is not None:
                found.append(quantity)
    return tuple(found)


def _quantity(item: object) -> Quantity | None:
    if not isinstance(item, dict):
        return None
    name = item.get("name")
    value = item.get("value")
    unit = item.get("unit")
    if not isinstance(name, str) or not isinstance(unit, str):
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return Quantity(name.strip().lower(), float(value), unit.strip())


def _units_ok(spec: TaskSpec, quantities: tuple[Quantity, ...]) -> bool:
    if not quantities:
        return False
    by_name: dict[str, Quantity] = {}
    for quantity in quantities:
        if canonical_unit(quantity.unit) is None:
            return False
        by_name.setdefault(quantity.name, quantity)
    for stated in spec.stated:
        found = by_name.get(stated.name)
        if found is None or not values_close(stated.value, stated.unit, found.value, found.unit):
            return False
    return True


def _equilibrium_ok(files: dict[str, bytes]) -> bool:
    saw_axis = False
    for data in files.values():
        parsed = _load_json(data)
        if not isinstance(parsed, dict):
            continue
        equilibrium = parsed.get("equilibrium")
        if equilibrium is None:
            continue
        if not isinstance(equilibrium, dict) or not equilibrium:
            return False
        for values in equilibrium.values():
            numbers = _number_list(values)
            if numbers is None or not _sums_to_zero(numbers):
                return False
            saw_axis = True
    return saw_axis


def _limits_ok(spec: TaskSpec, quantities: tuple[Quantity, ...]) -> bool:
    by_name = {quantity.name: quantity for quantity in quantities}
    for limit in spec.limits:
        found = by_name.get(limit.name)
        if found is None:
            return False
        value = convert(found.value, found.unit, limit.unit)
        if value is None or not _within(value, limit.bound, maximum=limit.maximum):
            return False
    return True


def _within(value: float, bound: float, *, maximum: bool) -> bool:
    tolerance = 1e-6 * max(abs(bound), 1.0)
    if maximum:
        return value <= bound + tolerance
    return value >= bound - tolerance


def _number_list(values: object) -> list[float] | None:
    if not isinstance(values, list) or not values:
        return None
    numbers: list[float] = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        numbers.append(float(value))
    return numbers


def _sums_to_zero(values: list[float]) -> bool:
    total = sum(values)
    scale = max(abs(value) for value in values)
    return abs(total) <= max(1e-6, 1e-4 * scale)


def _load_json(data: bytes) -> object:
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
