from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

_SUFFIXES = "md|txt|csv|json|py|ifc|ya?ml|html|xml|pdf|docx|xlsx|pptx"
_PATH = re.compile(
    rf"(?<![\w.-])(/?(?:[\w.-]+/)*[\w.-]+\.(?:{_SUFFIXES}))\b",
    re.IGNORECASE,
)
_UNIT = r"[A-Za-z][A-Za-z0-9]*(?:[./·*][A-Za-z0-9]+)*"
_LIMIT = re.compile(
    rf"\b(?P<name>[A-Za-z][A-Za-z0-9-]*)\s+must\s+be\s+at\s+(?P<sense>most|least)\s+"
    rf"(?P<value>[+-]?\d+(?:\.\d+)?)\s+(?P<unit>{_UNIT})",
    re.IGNORECASE,
)
_STATED = re.compile(
    rf"\b(?P<name>[A-Za-z][A-Za-z0-9-]*)\s+is\s+(?P<value>[+-]?\d+(?:\.\d+)?)\s+(?P<unit>{_UNIT})",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class UnitFactor:
    dimension: str
    scale: float


@dataclass(frozen=True)
class SiValue:
    dimension: str
    value: float


_UNITS: dict[str, UnitFactor] = {
    "m": UnitFactor("length", 1.0),
    "mm": UnitFactor("length", 1e-3),
    "cm": UnitFactor("length", 1e-2),
    "N": UnitFactor("force", 1.0),
    "kN": UnitFactor("force", 1e3),
    "Pa": UnitFactor("pressure", 1.0),
    "kPa": UnitFactor("pressure", 1e3),
    "MPa": UnitFactor("pressure", 1e6),
    "N/m": UnitFactor("force_per_length", 1.0),
    "kN/m": UnitFactor("force_per_length", 1e3),
    "N.m": UnitFactor("moment", 1.0),
    "kN.m": UnitFactor("moment", 1e3),
    "mm2": UnitFactor("area", 1e-6),
    "m2": UnitFactor("area", 1.0),
    "mm3": UnitFactor("volume", 1e-9),
    "m3": UnitFactor("volume", 1.0),
    "s": UnitFactor("time", 1.0),
    "kg": UnitFactor("mass", 1.0),
    "rad": UnitFactor("angle", 1.0),
    "deg": UnitFactor("angle", 0.017453292519943295),
    "dimensionless": UnitFactor("one", 1.0),
}
_UNIT_ALIASES = {
    "kn": "kN",
    "n": "N",
    "mpa": "MPa",
    "kpa": "kPa",
    "pa": "Pa",
    "kn/m": "kN/m",
    "n/m": "N/m",
    "kn.m": "kN.m",
    "n.m": "N.m",
    "knm": "kN.m",
    "nm": "N.m",
}


@dataclass(frozen=True)
class Quantity:
    name: str
    value: float
    unit: str


@dataclass(frozen=True)
class Limit:
    name: str
    bound: float
    unit: str
    maximum: bool


@dataclass(frozen=True)
class TaskSpec:
    deliverables: tuple[str, ...]
    stated: tuple[Quantity, ...]
    limits: tuple[Limit, ...]


def parse_task(instruction: str, workdir: str) -> TaskSpec:
    return TaskSpec(
        deliverables=_deliverables(instruction, workdir),
        stated=_stated(instruction),
        limits=_limits(instruction),
    )


def canonical_unit(unit: str) -> str | None:
    text = unit.strip().replace("·", ".").replace("*", ".").replace(" ", "")
    if text in _UNITS:
        return text
    lowered = text.lower()
    if lowered in _UNITS:
        return lowered
    return _UNIT_ALIASES.get(lowered)


def to_si(value: float, unit: str) -> SiValue | None:
    canonical = canonical_unit(unit)
    if canonical is None:
        return None
    factor = _UNITS[canonical]
    return SiValue(factor.dimension, value * factor.scale)


def values_close(left: float, left_unit: str, right: float, right_unit: str) -> bool:
    left_si = to_si(left, left_unit)
    right_si = to_si(right, right_unit)
    if left_si is None or right_si is None or left_si.dimension != right_si.dimension:
        return False
    scale = max(abs(left_si.value), abs(right_si.value), 1.0)
    return abs(left_si.value - right_si.value) <= 1e-6 * scale


def convert(value: float, unit: str, target: str) -> float | None:
    source = to_si(value, unit)
    target_name = canonical_unit(target)
    if source is None or target_name is None:
        return None
    factor = _UNITS[target_name]
    if source.dimension != factor.dimension or factor.scale == 0:
        return None
    return source.value / factor.scale


_DRAFTS = {
    ".json": b'{"status":"draft"}\n',
    ".csv": b"name,value,unit\n",
    ".py": b"def main() -> None:\n    return None\n",
    ".ifc": b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n",
    ".pdf": b"%PDF-1.4\n%draft\n",
    ".docx": b"PK\x03\x04",
    ".xlsx": b"PK\x03\x04",
    ".pptx": b"PK\x03\x04",
}
_TEXT_DRAFT = b"# Draft\n\nA complete deliverable exists before search starts.\n"


def draft_content(relative: str) -> bytes:
    return _DRAFTS.get(Path(relative).suffix.lower(), _TEXT_DRAFT)


def parse_model_files(content: str | None, allowed: tuple[str, ...]) -> dict[str, bytes]:
    parsed = _load_object(content)
    if not isinstance(parsed, dict):
        return {}
    files = parsed.get("files")
    if not isinstance(files, dict):
        return {}
    allowed_set = set(allowed)
    selected: dict[str, bytes] = {}
    for key, value in files.items():
        if not isinstance(key, str) or key not in allowed_set:
            continue
        text = _file_text(value)
        if text is not None:
            selected[key] = text.encode()
    return selected


def _deliverables(instruction: str, workdir: str) -> tuple[str, ...]:
    source = _section(instruction, "deliverables") or instruction
    found: list[str] = []
    for match in _PATH.finditer(source):
        path = _normalise_path(match.group(1), workdir)
        if path is not None and path not in found:
            found.append(path)
    if not found:
        found.append("deliverable.md")
    return tuple(found)


def _section(instruction: str, heading: str) -> str | None:
    lines = instruction.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip().rstrip(":").lower() == heading:
            start = index + 1
            break
    if start is None:
        return None
    collected: list[str] = []
    for line in lines[start:]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            break
        collected.append(line)
    return "\n".join(collected)


def _normalise_path(raw: str, workdir: str) -> str | None:
    text = raw.strip()
    root = workdir.strip().rstrip("/")
    if root and text.startswith(root + "/"):
        text = text[len(root) + 1 :]
    text = text.lstrip("/")
    parts = tuple(Path(text).parts)
    if not parts or any(part in {".", ".."} for part in parts):
        return None
    return "/".join(parts)


def _stated(instruction: str) -> tuple[Quantity, ...]:
    found: list[Quantity] = []
    seen: set[str] = set()
    for match in _STATED.finditer(instruction):
        name = match.group("name").lower()
        if name in seen:
            continue
        seen.add(name)
        found.append(Quantity(name, float(match.group("value")), match.group("unit")))
    return tuple(found)


def _limits(instruction: str) -> tuple[Limit, ...]:
    found: list[Limit] = []
    seen: set[str] = set()
    for match in _LIMIT.finditer(instruction):
        name = match.group("name").lower()
        if name in seen:
            continue
        seen.add(name)
        found.append(
            Limit(
                name=name,
                bound=float(match.group("value")),
                unit=match.group("unit"),
                maximum=match.group("sense").lower() == "most",
            )
        )
    return tuple(found)


def _load_object(content: str | None) -> object:
    if not content:
        return None
    text = content.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return None
        text = text[start : end + 1]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _file_text(value: object) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict | list):
        return json.dumps(value)
    return None
