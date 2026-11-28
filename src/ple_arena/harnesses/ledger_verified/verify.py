from __future__ import annotations

import ast
import csv
import io
import json
import math
import re
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from sympy import N, SympifyError, sympify

CheckName = Literal["units", "residual", "code_column", "file_type", "objective"]

_TOL = 1e-6
_MAX_EQUATION = 200
_NUMBER = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)"
_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_UNIT_TOKEN = r"[A-Za-z][A-Za-z0-9]*"
_NUMERIC = re.compile(r"^[0-9+\-*/().\s]+$")
_DELIVERABLE = re.compile(r"(?m)^deliverable:\s*(\S+)\s*$")
_TICK_PATH = re.compile(r"`(/[^`\s]+)`")
_UNIT = re.compile(rf"(?m)^unit:\s*({_NAME})\s+({_UNIT_TOKEN})\s*$")
_RESIDUAL = re.compile(r"(?m)^residual:\s*required\s*$")
_CODE = re.compile(rf"(?m)^code:\s*({_NAME})\s+({_NUMBER})\s+({_NUMBER})\s*$")
_QUANTITY = re.compile(rf"(?m)^[ \t]*({_NAME})[ \t]*[:=][ \t]*{_NUMBER}[ \t]+({_UNIT_TOKEN})[ \t]*$")
_EQUATION = re.compile(r"(?m)^equation:\s*(.+?)\s*$")
_OBJECTIVE = re.compile(r"objective:\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+))")


@dataclass(frozen=True)
class _Dimension:
    mass: int
    length: int
    time: int


_DIMENSIONS: dict[str, _Dimension] = {
    "g": _Dimension(1, 0, 0),
    "kg": _Dimension(1, 0, 0),
    "m": _Dimension(0, 1, 0),
    "cm": _Dimension(0, 1, 0),
    "mm": _Dimension(0, 1, 0),
    "km": _Dimension(0, 1, 0),
    "s": _Dimension(0, 0, 1),
    "min": _Dimension(0, 0, 1),
    "h": _Dimension(0, 0, 1),
    "N": _Dimension(1, 1, -2),
    "kN": _Dimension(1, 1, -2),
    "MN": _Dimension(1, 1, -2),
    "Pa": _Dimension(1, -1, -2),
    "kPa": _Dimension(1, -1, -2),
    "MPa": _Dimension(1, -1, -2),
    "GPa": _Dimension(1, -1, -2),
}


@dataclass(frozen=True)
class UnitNeed:
    symbol: str
    unit: str


@dataclass(frozen=True)
class CodeNeed:
    column: str
    lo: float
    hi: float


@dataclass(frozen=True)
class Obligations:
    files: tuple[str, ...]
    units: tuple[UnitNeed, ...]
    residual: bool
    codes: tuple[CodeNeed, ...]


@dataclass(frozen=True)
class Failure:
    check: CheckName
    path: str
    detail: str


@dataclass(frozen=True)
class Report:
    failures: tuple[Failure, ...]
    passes: int


@dataclass(frozen=True)
class Sealed:
    objective: float
    files: tuple[tuple[str, bytes], ...]


def parse_obligations(instruction: str, workdir: str) -> Obligations:
    paths: list[str] = []
    for raw in _DELIVERABLE.findall(instruction):
        _add_path(paths, raw, workdir)
    if not paths:
        for raw in _TICK_PATH.findall(instruction):
            if Path(raw).suffix:
                _add_path(paths, raw, workdir)
    if not paths:
        fallback = _resolve("out/draft.md", workdir)
        paths.append(fallback or f"{workdir.rstrip('/')}/out/draft.md")
    units = tuple(UnitNeed(symbol, unit) for symbol, unit in _UNIT.findall(instruction))
    codes = tuple(CodeNeed(column, float(lo), float(hi)) for column, lo, hi in _CODE.findall(instruction))
    return Obligations(files=tuple(paths), units=units, residual=_RESIDUAL.search(instruction) is not None, codes=codes)


def draft_text(files: Mapping[str, bytes | None]) -> str:
    parts: list[str] = []
    for data in files.values():
        if data:
            parts.append(data.decode("utf-8", errors="replace"))
    return "\n".join(parts)


def objective_of(text: str) -> float | None:
    found = _OBJECTIVE.findall(text)
    if not found:
        return None
    return float(found[-1])


def verify_draft(files: Mapping[str, bytes | None], obligations: Obligations) -> Report:
    failures: list[Failure] = []
    passes = 0
    for path in obligations.files:
        passes += 1
        failure = _file_type(path, files.get(path))
        if failure is not None:
            failures.append(failure)
    text = draft_text(files)
    fallback = obligations.files[0] if obligations.files else "-"
    for need in obligations.units:
        passes += 1
        failures.extend(_unit(text, need, fallback))
    if obligations.residual or _EQUATION.search(text):
        passes += 1
        failures.extend(_residual(text, obligations.residual, fallback))
    for need in obligations.codes:
        passes += 1
        failures.extend(_code(text, need, fallback))
    return Report(failures=tuple(failures), passes=passes)


def advance(sealed: Sealed | None, *, objective: float, files: tuple[tuple[str, bytes], ...]) -> tuple[Sealed, str]:
    if sealed is None:
        return Sealed(objective, files), "seal"
    if objective > sealed.objective:
        return Sealed(objective, files), "keep"
    return sealed, "reject"


def _add_path(paths: list[str], raw: str, workdir: str) -> None:
    resolved = _resolve(raw, workdir)
    if resolved and resolved not in paths:
        paths.append(resolved)


def _resolve(path: str, workdir: str) -> str | None:
    raw = path.replace("\\", "/")
    root = workdir.rstrip("/") or "/"
    if not raw.startswith("/"):
        raw = f"{root}/{raw}"
    parts: list[str] = []
    for piece in raw.split("/"):
        if piece in ("", "."):
            continue
        if piece == "..":
            if not parts:
                return None
            parts.pop()
            continue
        parts.append(piece)
    full = "/" + "/".join(parts)
    if full == root or full.startswith(f"{root}/"):
        return full
    return None


def _unit(text: str, need: UnitNeed, path: str) -> tuple[Failure, ...]:
    found: str | None = None
    for symbol, unit in _QUANTITY.findall(text):
        if symbol == need.symbol:
            found = unit
    if found is None:
        return (Failure("units", path, f"{need.symbol} missing"),)
    expected = _DIMENSIONS.get(need.unit)
    actual = _DIMENSIONS.get(found)
    if expected is None or actual is None or expected != actual:
        return (Failure("units", path, f"{need.symbol} declared {found}, instruction requires {need.unit}"),)
    return ()


def _residual(text: str, required: bool, path: str) -> tuple[Failure, ...]:
    found = [match.group(1) for match in _EQUATION.finditer(text)]
    if not found:
        if required:
            return (Failure("residual", path, "equation missing"),)
        return ()
    failures: list[Failure] = []
    for expr in found:
        if not _residual_ok(expr):
            failures.append(Failure("residual", path, f"equation residual failed: {expr}"))
    return tuple(failures)


def _residual_ok(expr: str) -> bool:
    if len(expr) > _MAX_EQUATION or _NUMERIC.fullmatch(expr) is None:
        return False
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return False
    if not _numeric_tree(tree):
        return False
    try:
        value = complex(N(sympify(expr)))
    except (SympifyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
        return False
    return (
        math.isfinite(value.real) and math.isfinite(value.imag) and abs(value.real) <= _TOL and abs(value.imag) <= _TOL
    )


def _numeric_tree(node: ast.AST) -> bool:
    if isinstance(node, ast.Expression):
        return _numeric_tree(node.body)
    if isinstance(node, ast.Constant):
        return isinstance(node.value, int | float)
    if isinstance(node, ast.UnaryOp):
        return isinstance(node.op, ast.UAdd | ast.USub) and _numeric_tree(node.operand)
    if isinstance(node, ast.BinOp):
        allowed = isinstance(node.op, ast.Add | ast.Sub | ast.Mult | ast.Div)
        return allowed and _numeric_tree(node.left) and _numeric_tree(node.right)
    return False


def _code(text: str, need: CodeNeed, path: str) -> tuple[Failure, ...]:
    rows = _table(text, need.column)
    if rows is None:
        return (Failure("code_column", path, f"column {need.column} missing"),)
    index = rows[0].index(need.column)
    if len(rows) == 1:
        return (Failure("code_column", path, f"{need.column} missing a value"),)
    for row in rows[1:]:
        if index >= len(row) or row[index] == "":
            return (Failure("code_column", path, f"{need.column} missing a value"),)
        try:
            value = float(row[index])
        except ValueError:
            return (Failure("code_column", path, f"{need.column} value {row[index]} is not a number"),)
        if value < need.lo or value > need.hi:
            return (Failure("code_column", path, f"{need.column}={value:g} outside [{need.lo:g}, {need.hi:g}]"),)
    return ()


def _table(text: str, column: str) -> list[list[str]] | None:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        cells = [cell.strip() for cell in line.split(",")]
        if column not in cells or len(cells) < 2:
            continue
        rows = [cells]
        width = len(cells)
        for nxt in lines[index + 1 :]:
            if not nxt.strip():
                break
            got = [cell.strip() for cell in nxt.split(",")]
            if len(got) != width:
                break
            rows.append(got)
        return rows
    return None


def _file_type(path: str, data: bytes | None) -> Failure | None:
    if data is None:
        return Failure("file_type", path, "file missing")
    suffix = Path(path).suffix.lower()
    return _FILE_CHECKS.get(suffix, _text)(path, data)


def _pdf(path: str, data: bytes) -> Failure | None:
    if data.startswith(b"%PDF"):
        return None
    return Failure("file_type", path, "pdf header missing")


def _office(path: str, data: bytes) -> Failure | None:
    if _zip_package(data):
        return None
    suffix = Path(path).suffix.lower().lstrip(".")
    return Failure("file_type", path, f"{suffix} package unreadable")


def _ifc(path: str, data: bytes) -> Failure | None:
    if data.startswith(b"ISO-10303-21"):
        return None
    return Failure("file_type", path, "ifc header missing")


def _json_file(path: str, data: bytes) -> Failure | None:
    try:
        json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return Failure("file_type", path, "json parse failed")
    return None


def _zip_package(data: bytes) -> bool:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            return package.testzip() is None and bool(package.namelist())
    except zipfile.BadZipFile:
        return False


def _csv(path: str, data: bytes) -> Failure | None:
    try:
        text = data.decode("utf-8")
        rows = list(csv.reader(io.StringIO(text)))
    except (UnicodeDecodeError, csv.Error):
        return Failure("file_type", path, "csv parse failed")
    if not any(any(cell.strip() for cell in row) for row in rows):
        return Failure("file_type", path, "csv parse failed")
    return None


def _text(path: str, data: bytes) -> Failure | None:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return Failure("file_type", path, "not utf-8 text")
    if not text.strip():
        return Failure("file_type", path, "empty text")
    return None


_FILE_CHECKS = {
    ".pdf": _pdf,
    ".xlsx": _office,
    ".docx": _office,
    ".ifc": _ifc,
    ".json": _json_file,
    ".csv": _csv,
}
