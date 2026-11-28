"""Pure deliverable gates. evaluate runs every gate."""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass

from ple_arena.harnesses.constraint_ledger.ledger import Ledger

_EQUATION = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([0-9+\-*/().\s]{1,64})")
_PDF = ".pdf"
_XLSX = ".xlsx"
_DOCX = ".docx"
_IFC = ".ifc"


@dataclass(frozen=True)
class GateVerdict:
    name: str
    passed: bool
    detail: str


@dataclass(frozen=True)
class GateReport:
    verdicts: tuple[GateVerdict, ...]
    g: int


def evaluate(
    files: dict[str, bytes | None],
    required: tuple[str, ...],
    ledger: Ledger,
    instruction: str,
) -> GateReport:
    verdicts = (
        pdf(files, required),
        xlsx(files, required),
        docx(files, required),
        ifc(files, required),
        units(files, required, ledger),
        sympy(files, required, ledger, instruction),
    )
    g = 1 if all(item.passed for item in verdicts) else 0
    return GateReport(verdicts=verdicts, g=g)


def pdf(files: dict[str, bytes | None], required: tuple[str, ...]) -> GateVerdict:
    needed = _ending(required, _PDF)
    if not needed:
        return GateVerdict("pdf", True, "none")
    if any(not _pdf_ok(files.get(path)) for path in needed):
        return GateVerdict("pdf", False, "invalid")
    return GateVerdict("pdf", True, "ok")


def xlsx(files: dict[str, bytes | None], required: tuple[str, ...]) -> GateVerdict:
    return _zip_gate("xlsx", files, required, _XLSX, ("[Content_Types].xml", "xl/workbook.xml"))


def docx(files: dict[str, bytes | None], required: tuple[str, ...]) -> GateVerdict:
    return _zip_gate("docx", files, required, _DOCX, ("[Content_Types].xml", "word/document.xml"))


def ifc(files: dict[str, bytes | None], required: tuple[str, ...]) -> GateVerdict:
    needed = _ending(required, _IFC)
    if not needed:
        return GateVerdict("ifc", True, "none")
    if any(not _ifc_ok(files.get(path)) for path in needed):
        return GateVerdict("ifc", False, "invalid")
    return GateVerdict("ifc", True, "ok")


def units(files: dict[str, bytes | None], required: tuple[str, ...], ledger: Ledger) -> GateVerdict:
    wanted = [item.value for item in ledger.constraints if item.kind == "unit"]
    if not wanted:
        return GateVerdict("units", True, "none")
    text = _latin(files, required)
    missing = [token for token in wanted if token not in text]
    if missing:
        return GateVerdict("units", False, "missing")
    return GateVerdict("units", True, "ok")


def sympy(
    files: dict[str, bytes | None],
    required: tuple[str, ...],
    ledger: Ledger,
    instruction: str,
) -> GateVerdict:
    from sympy.parsing.sympy_parser import parse_expr  # noqa: PLC0415

    equations = _equations(instruction)
    if not equations:
        return GateVerdict("sympy", True, "none")
    tolerance = _tolerance(ledger)
    text = _latin(files, required)
    for lhs, rhs in equations:
        try:
            expected = float(parse_expr(rhs))
        except (TypeError, ValueError):
            return GateVerdict("sympy", False, "unparsed")
        if not _seen_value(text, lhs, expected, tolerance):
            return GateVerdict("sympy", False, lhs)
    return GateVerdict("sympy", True, "ok")


def _zip_gate(
    name: str,
    files: dict[str, bytes | None],
    required: tuple[str, ...],
    suffix: str,
    names: tuple[str, ...],
) -> GateVerdict:
    needed = _ending(required, suffix)
    if not needed:
        return GateVerdict(name, True, "none")
    if any(not _zip_has(files.get(path), names) for path in needed):
        return GateVerdict(name, False, "invalid")
    return GateVerdict(name, True, "ok")


def _ending(required: tuple[str, ...], suffix: str) -> tuple[str, ...]:
    return tuple(path for path in required if path.endswith(suffix))


def _pdf_ok(data: bytes | None) -> bool:
    return data is not None and data.startswith(b"%PDF-") and b"%%EOF" in data


def _ifc_ok(data: bytes | None) -> bool:
    if data is None:
        return False
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return "ISO-10303-21" in text and "END-ISO-10303-21" in text


def _zip_has(data: bytes | None, names: tuple[str, ...]) -> bool:
    if data is None:
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            present = set(archive.namelist())
    except (zipfile.BadZipFile, ValueError):
        return False
    return all(name in present for name in names)


def _latin(files: dict[str, bytes | None], required: tuple[str, ...]) -> str:
    parts: list[str] = []
    for path in required:
        data = files.get(path)
        if data is None:
            continue
        parts.append(data.decode("latin-1"))
    return "\n".join(parts)


def _equations(instruction: str) -> tuple[tuple[str, str], ...]:
    found: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for match in _EQUATION.finditer(instruction):
        rhs = _rhs(match.group(2))
        if rhs is None:
            continue
        item = (match.group(1), rhs)
        if item in seen:
            continue
        seen.add(item)
        found.append(item)
    return tuple(found)


def _rhs(raw: str) -> str | None:
    rhs = raw.strip()
    if rhs.endswith("."):
        rhs = rhs[:-1].strip()
    if not rhs or len(rhs) > 64:
        return None
    if re.fullmatch(r"[0-9+\-*/().\s]+", rhs) is None:
        return None
    return rhs


def _tolerance(ledger: Ledger) -> float:
    for item in ledger.constraints:
        if item.kind != "tolerance":
            continue
        try:
            return abs(float(item.value))
        except ValueError:
            continue
    return 1e-6


def _seen_value(text: str, lhs: str, expected: float, tolerance: float) -> bool:
    pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(lhs)}\s*=\s*([+-]?\d+(?:\.\d+)?)")
    return any(abs(float(match.group(1)) - expected) <= tolerance for match in pattern.finditer(text))
