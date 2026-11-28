from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import sympy
from sympy.parsing.sympy_parser import (
    TokenError,
    convert_xor,
    implicit_multiplication_application,
    parse_expr,
    standard_transformations,
)

_UNIT_LINE = re.compile(r"(?m)^UNIT\s+(.+)$")
_SYMPY_LINE = re.compile(r"(?m)^SYMPY\s+(.+)$")
_SYMPY_CHARS = re.compile(r"^[0-9A-Za-z_+\-*/^().,\s]+$")
_NUMBER = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_TRANSFORMATIONS = (*standard_transformations, implicit_multiplication_application, convert_xor)
_SYMPY_FUNCTIONS = {
    "sin": sympy.sin,
    "cos": sympy.cos,
    "tan": sympy.tan,
    "asin": sympy.asin,
    "acos": sympy.acos,
    "atan": sympy.atan,
    "exp": sympy.exp,
    "log": sympy.log,
    "ln": sympy.log,
    "sqrt": sympy.sqrt,
    "Abs": sympy.Abs,
    "sign": sympy.sign,
    "sinh": sympy.sinh,
    "cosh": sympy.cosh,
    "tanh": sympy.tanh,
    "pi": sympy.pi,
    "E": sympy.E,
}
_PDF_MIN = 128
_STREAM = re.compile(rb"stream\r?\n(.*?)endstream", re.DOTALL)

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
    except (
        zipfile.BadZipFile,
        zlib.error,
        ET.ParseError,
        UnicodeError,
        json.JSONDecodeError,
        ValueError,
        OSError,
    ):
        return False


def _suffix_ok(suffix: str, data: bytes) -> bool:
    member = _OFFICE.get(suffix)
    if suffix == ".pdf":
        ok = _pdf_ok(data)
    elif member is not None:
        ok = _office_ok(data, member)
    elif suffix == ".ifc":
        ok = _ifc_ok(data)
    elif suffix == ".json":
        json.loads(data)
        ok = True
    elif suffix in _TEXT:
        data.decode("utf-8")
        ok = bool(data)
    else:
        ok = True
    return ok


def verify_deliverables(files: dict[str, bytes]) -> GateResult:
    try:
        files_ok = all(file_ok(path, data) and _substantive(path, data) for path, data in files.items())
        text = deliverable_text(files)
        units_ok = _units_ok(text)
        sympy_ok = _sympy_ok(text)
    except (
        zipfile.BadZipFile,
        zlib.error,
        ET.ParseError,
        UnicodeError,
        json.JSONDecodeError,
        ValueError,
        OSError,
    ):
        return GateResult(False, False, False, False, ("files",))
    failures: list[str] = []
    if not files_ok:
        failures.append("files")
    if not units_ok:
        failures.append("units")
    if not sympy_ok:
        failures.append("sympy")
    return GateResult(files_ok and units_ok and sympy_ok, files_ok, units_ok, sympy_ok, tuple(failures))


def deliverable_text(files: dict[str, bytes]) -> str:
    return "\n".join(_extract(path, data) for path, data in files.items())


def _pdf_ok(data: bytes) -> bool:
    if len(data) < _PDF_MIN or not data.startswith(b"%PDF-"):
        return False
    if b"%%EOF" not in data[-64:] or b"/Root" not in data:
        return False
    marker = data.rfind(b"startxref")
    if marker < 0:
        return False
    lines = data[marker:].splitlines()
    if len(lines) < 2 or not lines[1].strip().isdigit():
        return False
    offset = int(lines[1].strip())
    if offset < 0 or offset + 4 > len(data):
        return False
    pointed = data[offset : offset + 16]
    return pointed.startswith(b"xref") or b" obj" in pointed or pointed[:1].isdigit()


def _office_ok(data: bytes, member: str) -> bool:
    with zipfile.ZipFile(BytesIO(data)) as zipped:
        if zipped.testzip() is not None:
            return False
        names = set(zipped.namelist())
        if "[Content_Types].xml" not in names or member not in names:
            return False
        types = zipped.read("[Content_Types].xml")
        part = zipped.read(member)
    if member.encode() not in types and f"/{member}".encode() not in types:
        return False
    ET.fromstring(types)
    ET.fromstring(part)
    return True


def _ifc_ok(data: bytes) -> bool:
    text = data.decode("utf-8")
    if "\x00" in text or "ISO-10303-21" not in text or "END-ISO-10303-21" not in text:
        return False
    if "FILE_SCHEMA" not in text:
        return False
    return re.search(r"#\d+\s*=", text) is not None


def _extract(path: str, data: bytes) -> str:
    suffix = Path(path).suffix.lower()
    try:
        if suffix == ".json":
            return _json_text(data)
        if suffix == ".pdf":
            return _pdf_text(data)
        if suffix in _OFFICE:
            return _office_text(data)
        if suffix in _TEXT or suffix == ".ifc":
            return _plain(data.decode("utf-8", errors="replace"))
        return _plain(data.decode("latin-1", errors="replace"))
    except (zipfile.BadZipFile, zlib.error, ET.ParseError, UnicodeError, ValueError, OSError):
        return ""


def _plain(text: str) -> str:
    return re.sub(r"<[^>\n]+>", "\n", text)


def _json_text(data: bytes) -> str:
    raw = data.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, UnicodeError, ValueError):
        return _plain(raw)
    return _plain(raw) + "\n" + _json_fields(parsed)


def _json_fields(value: object) -> str:
    lines: list[str] = []
    if isinstance(value, dict):
        for child in value.values():
            lines.append(_json_fields(child))
    elif isinstance(value, list):
        for child in value:
            lines.append(_json_fields(child))
    elif isinstance(value, str):
        lines.append(value)
    return "\n".join(lines)


def _pdf_text(data: bytes) -> str:
    parts = [data.decode("latin-1", errors="replace")]
    for match in _STREAM.finditer(data):
        raw = match.group(1).rstrip(b"\r\n")
        for wbits in (-zlib.MAX_WBITS, zlib.MAX_WBITS):
            try:
                parts.append(zlib.decompress(raw, wbits).decode("latin-1", errors="replace"))
            except zlib.error:
                continue
            else:
                break
    return _plain(_pdf_literals("\n".join(parts)))


def _pdf_literals(text: str) -> str:
    found = [text]
    index = 0
    while index < len(text):
        if text[index] == "[":
            array, nxt = _pdf_tj_array(text, index)
            if array is not None:
                found.append(array)
                index = nxt
                continue
        if text[index] == "(":
            literal, nxt = _pdf_literal(text, index)
            if literal is not None:
                found.append(literal)
                index = nxt
                continue
        index += 1
    return "\n".join(found)


def _pdf_literal(text: str, index: int) -> tuple[str | None, int]:
    depth = 0
    buf: list[str] = []
    cursor = index
    while cursor < len(text):
        char = text[cursor]
        if char == "\\" and cursor + 1 < len(text):
            if depth > 0:
                buf.append(char)
                buf.append(text[cursor + 1])
            cursor += 2
            continue
        if char == "(":
            if depth > 0:
                buf.append(char)
            depth += 1
            cursor += 1
            continue
        if char == ")":
            depth -= 1
            if depth == 0:
                return _unescape_pdf("".join(buf)), cursor + 1
            buf.append(char)
            cursor += 1
            continue
        if depth > 0:
            buf.append(char)
        cursor += 1
    return None, index + 1


def _pdf_tj_array(text: str, index: int) -> tuple[str | None, int]:
    cursor = index + 1
    parts: list[str] = []
    while cursor < len(text):
        char = text[cursor]
        if char.isspace():
            cursor += 1
            continue
        if char == "]":
            rest = text[cursor + 1 :].lstrip()
            if rest.startswith("TJ"):
                return "".join(parts), len(text) - len(rest) + 2
            return None, index + 1
        if char == "(":
            literal, cursor = _pdf_literal(text, cursor)
            if literal is None:
                return None, index + 1
            parts.append(literal)
            continue
        if char in "+-" or char.isdigit():
            cursor += 1
            while cursor < len(text) and (text[cursor].isdigit() or text[cursor] in ".+-"):
                cursor += 1
            continue
        cursor += 1
    return None, index + 1


def _unescape_pdf(raw: str) -> str:
    out: list[str] = []
    index = 0
    while index < len(raw):
        if raw[index] == "\\" and index + 1 < len(raw):
            nxt = raw[index + 1]
            out.append({"n": "\n", "r": "\r", "t": "\t", "(": "(", ")": ")", "\\": "\\"}.get(nxt, nxt))
            index += 2
            continue
        out.append(raw[index])
        index += 1
    return "".join(out)


def _substantive(path: str, data: bytes) -> bool:
    member = _OFFICE.get(Path(path).suffix.lower())
    if member is None:
        return True
    try:
        with zipfile.ZipFile(BytesIO(data)) as zipped:
            root = ET.fromstring(zipped.read(member))
    except (zipfile.BadZipFile, zlib.error, ET.ParseError, UnicodeError, ValueError, OSError):
        return False
    return len(list(root)) > 0 or bool((root.text or "").strip())


def _office_text(data: bytes) -> str:
    with zipfile.ZipFile(BytesIO(data)) as zipped:
        parts = [
            zipped.read(name).decode("utf-8", errors="replace") for name in zipped.namelist() if name.endswith(".xml")
        ]
    return _plain("\n".join(parts))


def _units_ok(text: str) -> bool:
    lines = _UNIT_LINE.findall(text)
    return bool(lines) and all(_unit_line_ok(line) for line in lines)


def _unit_line_ok(expr: str) -> bool:
    if not expr.strip() or len(expr) > 180 or not _combines(expr):
        return False
    try:
        _parse_unit(expr)
    except UnitError:
        return False
    return True


def _combines(expr: str) -> bool:
    try:
        tokens = _tokenize(expr)
    except UnitError:
        return False
    prev_value = False
    for tok in tokens:
        if tok.kind == "op" and tok.text in {"*", "/", "**"}:
            return True
        if tok.kind == "op" and tok.text in {"+", "-"} and prev_value:
            return True
        prev_value = tok.kind in {"num", "unit"} or tok.text == ")"
    return False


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
    if "".join(lhs.split()) == "".join(rhs.split()):
        return False
    names = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", f"{lhs} {rhs}"))
    locals_ = {name: _SYMPY_FUNCTIONS.get(name, sympy.Symbol(name)) for name in names}
    try:
        left = parse_expr(lhs, local_dict=locals_, transformations=_TRANSFORMATIONS)
        right = parse_expr(rhs, local_dict=locals_, transformations=_TRANSFORMATIONS)
        delta = sympy.simplify(left - right)
    except (sympy.SympifyError, TypeError, ValueError, SyntaxError, TokenError, AttributeError):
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
        if expr.startswith("**", index) or expr[index] == "^":
            tokens.append(_Tok("op", "**"))
            index += 2 if expr.startswith("**", index) else 1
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
        atom = self._power(self._atom())
        if sign < 0:
            return _Value(-atom.mag, atom.dim)
        return atom

    def _power(self, base: _Value) -> _Value:
        while True:
            nxt = self._peek()
            if nxt is None or nxt.text != "**":
                return base
            self._pop()
            sign = 1
            nxt = self._peek()
            if nxt is not None and nxt.kind == "op" and nxt.text in {"+", "-"}:
                self._pop()
                if nxt.text == "-":
                    sign = -1
            exp = self._pop()
            if exp.kind != "num" or exp.number != int(exp.number):
                raise UnitError
            power = int(exp.number) * sign
            mass, length, time, current, temp, amount, luminous = base.dim
            base = _Value(
                base.mag**power,
                (
                    mass * power,
                    length * power,
                    time * power,
                    current * power,
                    temp * power,
                    amount * power,
                    luminous * power,
                ),
            )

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
