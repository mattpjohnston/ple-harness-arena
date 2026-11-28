from __future__ import annotations

import json
import re
import zipfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import sympy
from sympy.parsing.sympy_parser import (
    implicit_multiplication_application,
    parse_expr,
    standard_transformations,
)

_UNIT_LINE = re.compile(r"(?m)^UNIT\s+(.+)$")
_SYMPY_LINE = re.compile(r"(?m)^SYMPY\s+(.+)$")
_SYMPY_CHARS = re.compile(r"^[0-9A-Za-z_+\-*/^().,\s]+$")
_NUMBER = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)")
_TRANSFORMATIONS = (*standard_transformations, implicit_multiplication_application)

_DIMLESS = (0, 0, 0, 0, 0, 0, 0)
_Dim = tuple[int, int, int, int, int, int, int]

_UNITS: dict[str, _Dim] = {
    "m": (1, 0, 0, 0, 0, 0, 0),
    "mm": (1, 0, 0, 0, 0, 0, 0),
    "km": (1, 0, 0, 0, 0, 0, 0),
    "kg": (0, 1, 0, 0, 0, 0, 0),
    "g": (0, 1, 0, 0, 0, 0, 0),
    "s": (0, 0, 1, 0, 0, 0, 0),
    "N": (1, 1, -2, 0, 0, 0, 0),
    "kN": (1, 1, -2, 0, 0, 0, 0),
    "Pa": (-1, 1, -2, 0, 0, 0, 0),
    "kPa": (-1, 1, -2, 0, 0, 0, 0),
    "MPa": (-1, 1, -2, 0, 0, 0, 0),
    "J": (2, 1, -2, 0, 0, 0, 0),
    "kJ": (2, 1, -2, 0, 0, 0, 0),
    "W": (2, 1, -3, 0, 0, 0, 0),
    "kW": (2, 1, -3, 0, 0, 0, 0),
    "Hz": (0, 0, -1, 0, 0, 0, 0),
    "V": (2, 1, -3, -1, 0, 0, 0),
    "A": (0, 0, 0, 1, 0, 0, 0),
}
_UNIT_NAMES = tuple(sorted(_UNITS, key=len, reverse=True))
_OFFICE = {".xlsx": "xl/workbook.xml", ".docx": "word/document.xml", ".pptx": "ppt/presentation.xml"}
_TEXT = {".csv", ".md", ".txt", ".py", ".yaml", ".yml", ".html", ".xml"}


class UnitError(Exception):
    pass


@dataclass(frozen=True)
class GateResult:
    passed: bool
    files_ok: bool
    units_ok: bool
    sympy_ok: bool
    failures: tuple[str, ...]


@dataclass(frozen=True)
class _Value:
    mag: float
    dim: _Dim


@dataclass(frozen=True)
class _Tok:
    kind: str
    text: str
    number: float = 0.0


def file_ok(path: str, data: bytes | None) -> bool:
    if not data:
        return False
    try:
        return _suffix_ok(Path(path).suffix.lower(), data)
    except (zipfile.BadZipFile, UnicodeError, json.JSONDecodeError, ValueError):
        return False


def _suffix_ok(suffix: str, data: bytes) -> bool:
    member = _OFFICE.get(suffix)
    if suffix == ".pdf":
        ok = data.startswith(b"%PDF-") and b"%%EOF" in data
    elif member is not None:
        ok = _zip_has(data, member)
    elif suffix == ".ifc":
        text = data.decode("utf-8")
        ok = "ISO-10303-21" in text and "END-ISO-10303-21" in text
    elif suffix == ".json":
        json.loads(data)
        ok = True
    elif suffix in _TEXT:
        data.decode("utf-8")
        ok = True
    else:
        ok = True
    return ok


def verify_deliverables(files: dict[str, bytes]) -> GateResult:
    files_ok = all(file_ok(path, data) for path, data in files.items())
    text = "\n".join(_extract(path, data) for path, data in files.items())
    units_ok = _units_ok(text)
    sympy_ok = _sympy_ok(text)
    failures: list[str] = []
    if not files_ok:
        failures.append("files")
    if not units_ok:
        failures.append("units")
    if not sympy_ok:
        failures.append("sympy")
    return GateResult(files_ok and units_ok and sympy_ok, files_ok, units_ok, sympy_ok, tuple(failures))


def _zip_has(data: bytes, member: str) -> bool:
    with zipfile.ZipFile(BytesIO(data)) as zipped:
        names = set(zipped.namelist())
    return "[Content_Types].xml" in names and member in names


def _extract(path: str, data: bytes) -> str:
    suffix = Path(path).suffix.lower()
    if suffix in _TEXT or suffix in {".json", ".ifc"}:
        return data.decode("utf-8", errors="replace")
    if suffix in _OFFICE:
        try:
            with zipfile.ZipFile(BytesIO(data)) as zipped:
                parts = [
                    zipped.read(name).decode("utf-8", errors="replace")
                    for name in zipped.namelist()
                    if name.endswith(".xml")
                ]
        except zipfile.BadZipFile:
            return ""
        return "\n".join(parts)
    return data.decode("latin-1", errors="replace")


def _units_ok(text: str) -> bool:
    lines = _UNIT_LINE.findall(text)
    return bool(lines) and all(_unit_line_ok(line) for line in lines)


def _unit_line_ok(expr: str) -> bool:
    if not expr.strip() or len(expr) > 180:
        return False
    try:
        _parse_unit(expr)
    except UnitError:
        return False
    return True


def _sympy_ok(text: str) -> bool:
    lines = _SYMPY_LINE.findall(text)
    return bool(lines) and all(_sympy_line_ok(line) for line in lines)


def _sympy_line_ok(expr: str) -> bool:
    if "==" not in expr:
        return False
    lhs, rhs = (side.strip() for side in expr.split("==", 1))
    if not lhs or not rhs or len(lhs) > 180 or len(rhs) > 180:
        return False
    if _SYMPY_CHARS.fullmatch(lhs) is None or _SYMPY_CHARS.fullmatch(rhs) is None:
        return False
    try:
        left = parse_expr(lhs, transformations=_TRANSFORMATIONS)
        right = parse_expr(rhs, transformations=_TRANSFORMATIONS)
        delta = sympy.simplify(left - right)
    except (sympy.SympifyError, TypeError, ValueError, SyntaxError):
        return False
    return delta == 0


def _parse_unit(expr: str) -> _Value:
    tokens = _tokenize(expr)
    if not tokens:
        raise UnitError
    parser = _Parser(tokens)
    value = parser.expr()
    if parser.i != len(tokens):
        raise UnitError
    return value


def _tokenize(expr: str) -> list[_Tok]:
    tokens: list[_Tok] = []
    index = 0
    while index < len(expr):
        if expr[index].isspace():
            index += 1
            continue
        if expr[index] in "+-*/()":
            tokens.append(_Tok("op", expr[index]))
            index += 1
            continue
        number = _NUMBER.match(expr, index)
        if number is not None:
            tokens.append(_Tok("num", number.group(), float(number.group())))
            index = number.end()
            continue
        unit = _match_unit(expr, index)
        if unit is None:
            raise UnitError
        tokens.append(_Tok("unit", unit))
        index += len(unit)
    return tokens


def _match_unit(text: str, index: int) -> str | None:
    for name in _UNIT_NAMES:
        end = index + len(name)
        if text.startswith(name, index) and (end == len(text) or not text[end].isalpha()):
            return name
    return None


class _Parser:
    def __init__(self, tokens: list[_Tok]) -> None:
        self._tokens = tokens
        self.i = 0

    def expr(self) -> _Value:
        left = self.term()
        while True:
            nxt = self._peek()
            if nxt is None or nxt.kind != "op" or nxt.text not in {"+", "-"}:
                return left
            op = self._pop()
            right = self.term()
            if left.dim != right.dim:
                raise UnitError
            mag = left.mag + right.mag if op.text == "+" else left.mag - right.mag
            left = _Value(mag, left.dim)

    def term(self) -> _Value:
        left = self.factor()
        while True:
            nxt = self._peek()
            if nxt is not None and nxt.kind == "op" and nxt.text in {"*", "/"}:
                op = self._pop()
                right = self.factor()
                left = _div(left, right) if op.text == "/" else _mul(left, right)
                continue
            if nxt is not None and (nxt.kind in {"num", "unit"} or nxt.text == "("):
                left = _mul(left, self.factor())
                continue
            return left

    def factor(self) -> _Value:
        sign = 1.0
        while True:
            nxt = self._peek()
            if nxt is None or nxt.kind != "op" or nxt.text not in {"+", "-"}:
                break
            self._pop()
            if nxt.text == "-":
                sign = -sign
        atom = self._atom()
        if sign < 0:
            return _Value(-atom.mag, atom.dim)
        return atom

    def _atom(self) -> _Value:
        tok = self._pop()
        if tok.kind == "num":
            return _Value(tok.number, _DIMLESS)
        if tok.kind == "unit":
            return _Value(1.0, _UNITS[tok.text])
        if tok.kind == "op" and tok.text == "(":
            value = self.expr()
            close = self._pop()
            if close.kind != "op" or close.text != ")":
                raise UnitError
            return value
        raise UnitError

    def _peek(self) -> _Tok | None:
        if self.i >= len(self._tokens):
            return None
        return self._tokens[self.i]

    def _pop(self) -> _Tok:
        tok = self._peek()
        if tok is None:
            raise UnitError
        self.i += 1
        return tok


def _mul(left: _Value, right: _Value) -> _Value:
    return _Value(left.mag * right.mag, _add_dim(left.dim, right.dim, 1))


def _div(left: _Value, right: _Value) -> _Value:
    if right.mag == 0:
        raise UnitError
    return _Value(left.mag / right.mag, _add_dim(left.dim, right.dim, -1))


def _add_dim(left: _Dim, right: _Dim, sign: int) -> _Dim:
    return (
        left[0] + sign * right[0],
        left[1] + sign * right[1],
        left[2] + sign * right[2],
        left[3] + sign * right[3],
        left[4] + sign * right[4],
        left[5] + sign * right[5],
        left[6] + sign * right[6],
    )
