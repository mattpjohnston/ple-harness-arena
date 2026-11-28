"""Pure deliverable gates. evaluate runs every gate."""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass
from tokenize import TokenError

from sympy import Expr, Symbol
from sympy.parsing.sympy_parser import parse_expr

from ple_arena.harnesses.constraint_ledger.ledger import Ledger

_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_LHS = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*=")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NUM_TOKEN = re.compile(_NUMBER)
_PDF = ".pdf"
_XLSX = ".xlsx"
_DOCX = ".docx"
_PPTX = ".pptx"
_IFC = ".ifc"
_PLAIN = (".md", ".csv", ".json", ".txt")
_MIN_PDF = 64
_XLSX_MARKER = b"spreadsheetml"
_DOCX_MARKER = b"wordprocessingml"
_PPTX_MARKER = b"presentationml"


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
        pptx(files, required),
        ifc(files, required),
        plain(files, required),
        units(files, required, ledger),
        sympy(files, required, ledger, instruction),
    )
    g = 1 if required and all(item.passed for item in verdicts) else 0
    return GateReport(verdicts=verdicts, g=g)


def file_text(path: str, data: bytes) -> str:
    lower = path.lower()
    if lower.endswith((".xlsx", ".docx", ".pptx")):
        return _office_text(data)
    if lower.endswith(".pdf"):
        return _pdf_text(data)
    return data.decode("utf-8", errors="replace")


def pdf(files: dict[str, bytes | None], required: tuple[str, ...]) -> GateVerdict:
    needed = _ending(required, _PDF)
    if not needed:
        return GateVerdict("pdf", True, "none")
    if any(not _pdf_ok(files.get(path)) for path in needed):
        return GateVerdict("pdf", False, "invalid")
    return GateVerdict("pdf", True, "ok")


def xlsx(files: dict[str, bytes | None], required: tuple[str, ...]) -> GateVerdict:
    return _zip_gate(
        "xlsx",
        files,
        required,
        suffix=_XLSX,
        names=("[Content_Types].xml", "xl/workbook.xml"),
        marker=_XLSX_MARKER,
    )


def docx(files: dict[str, bytes | None], required: tuple[str, ...]) -> GateVerdict:
    return _zip_gate(
        "docx",
        files,
        required,
        suffix=_DOCX,
        names=("[Content_Types].xml", "word/document.xml"),
        marker=_DOCX_MARKER,
    )


def pptx(files: dict[str, bytes | None], required: tuple[str, ...]) -> GateVerdict:
    return _zip_gate(
        "pptx",
        files,
        required,
        suffix=_PPTX,
        names=("[Content_Types].xml", "ppt/presentation.xml"),
        marker=_PPTX_MARKER,
    )


def ifc(files: dict[str, bytes | None], required: tuple[str, ...]) -> GateVerdict:
    needed = _ending(required, _IFC)
    if not needed:
        return GateVerdict("ifc", True, "none")
    if any(not _ifc_ok(files.get(path)) for path in needed):
        return GateVerdict("ifc", False, "invalid")
    return GateVerdict("ifc", True, "ok")


def plain(files: dict[str, bytes | None], required: tuple[str, ...]) -> GateVerdict:
    needed = tuple(path for path in required if path.lower().endswith(_PLAIN))
    if not needed:
        return GateVerdict("files", True, "none")
    if any(not files.get(path) for path in needed):
        return GateVerdict("files", False, "missing")
    return GateVerdict("files", True, "ok")


def units(files: dict[str, bytes | None], required: tuple[str, ...], ledger: Ledger) -> GateVerdict:
    wanted = [item.value for item in ledger.constraints if item.kind == "unit"]
    if not wanted:
        return GateVerdict("units", True, "none")
    text = _text(files, required)
    missing = [token for token in wanted if not _has_token(text, token)]
    if missing:
        return GateVerdict("units", False, "missing")
    return GateVerdict("units", True, "ok")


def sympy(
    files: dict[str, bytes | None],
    required: tuple[str, ...],
    ledger: Ledger,
    instruction: str,
) -> GateVerdict:
    equations, fault = _equations(instruction)
    if fault:
        return GateVerdict("sympy", False, fault)
    if not equations:
        return GateVerdict("sympy", True, "none")
    tolerance = _tolerance(ledger)
    text = _text(files, required)
    for lhs, expected in equations:
        if not _seen_value(text, lhs, expected, tolerance):
            return GateVerdict("sympy", False, lhs)
    return GateVerdict("sympy", True, "ok")


def _zip_gate(
    name: str,
    files: dict[str, bytes | None],
    required: tuple[str, ...],
    *,
    suffix: str,
    names: tuple[str, ...],
    marker: bytes,
) -> GateVerdict:
    needed = _ending(required, suffix)
    if not needed:
        return GateVerdict(name, True, "none")
    if any(not _zip_ok(files.get(path), names, marker) for path in needed):
        return GateVerdict(name, False, "invalid")
    return GateVerdict(name, True, "ok")


def _ending(required: tuple[str, ...], suffix: str) -> tuple[str, ...]:
    return tuple(path for path in required if path.lower().endswith(suffix))


def _pdf_ok(data: bytes | None) -> bool:
    if data is None or len(data) < _MIN_PDF:
        return False
    if not data.startswith(b"%PDF-") or b"%%EOF" not in data:
        return False
    return b" obj" in data and b"endobj" in data


def _ifc_ok(data: bytes | None) -> bool:
    if data is None or len(data) < 40:
        return False
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    folded = text.upper()
    if "ISO-10303-21" not in text or "END-ISO-10303-21" not in text:
        return False
    if "DATA;" not in folded:
        return False
    return re.search(r"#\d+\s*=\s*IFC", text, re.IGNORECASE) is not None


def _zip_ok(data: bytes | None, names: tuple[str, ...], marker: bytes) -> bool:
    if data is None:
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if archive.testzip() is not None:
                return False
            present = set(archive.namelist())
            if any(name not in present for name in names):
                return False
            content_types = archive.read("[Content_Types].xml")
            payload = archive.read(names[-1])
    except (zipfile.BadZipFile, ValueError, KeyError, RuntimeError, zlib.error):
        return False
    return marker in content_types and len(payload) > 0 and _xml_ok(content_types) and _xml_ok(payload)


def _text(files: dict[str, bytes | None], required: tuple[str, ...]) -> str:
    parts: list[str] = []
    for path in required:
        data = files.get(path)
        if not data:
            continue
        parts.append(file_text(path, data))
    return "\n".join(parts)


def _pdf_text(data: bytes) -> str:
    parts = [data.decode("latin-1", errors="replace")]
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.DOTALL):
        try:
            parts.append(zlib.decompress(match.group(1)).decode("latin-1", errors="replace"))
        except zlib.error:
            continue
    return "\n".join(parts)


def _office_text(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            chunks: list[str] = []
            for name in archive.namelist():
                if not name.endswith(".xml"):
                    continue
                raw = archive.read(name)
                chunks.append(re.sub(r"<[^>]+>", " ", raw.decode("utf-8", errors="replace")))
    except (zipfile.BadZipFile, ValueError, RuntimeError, zlib.error):
        return ""
    return "\n".join(chunks)


def _xml_ok(data: bytes) -> bool:
    try:
        ET.fromstring(data)
    except ET.ParseError:
        return False
    return True


def _has_token(text: str, token: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])", text) is not None


def _equations(instruction: str) -> tuple[tuple[tuple[str, float], ...], str | None]:
    parts: list[tuple[str, str]] = []
    for match in _LHS.finditer(instruction):
        rhs, fault = _read_rhs(instruction, match.end())
        if fault:
            return (), fault
        if rhs is None:
            continue
        parts.append((match.group(1), rhs))
    return _solve(parts)


def _solve(parts: list[tuple[str, str]]) -> tuple[tuple[tuple[str, float], ...], str | None]:
    known: dict[str, float] = {}
    found: list[tuple[str, float]] = []
    seen: set[str] = set()
    pending = parts
    moved = True
    while moved and pending:
        moved = False
        rest: list[tuple[str, str]] = []
        for lhs, rhs in pending:
            kind, value = _classify(rhs, known)
            if kind in {"residual", "malformed"}:
                return (), kind
            if kind == "value" and value is not None:
                moved = True
                if lhs not in seen:
                    seen.add(lhs)
                    known[lhs] = value
                    found.append((lhs, value))
                continue
            rest.append((lhs, rhs))
        pending = rest
    return tuple(found), None


def _classify(rhs: str, known: dict[str, float]) -> tuple[str, float | None]:
    value = _parsed_expr(rhs, known)
    if isinstance(value, str):
        return value, None
    if value.free_symbols:
        return "symbol", None
    if value.is_finite is not True:
        return "residual", None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "malformed", None
    return "value", number


def _parsed_expr(rhs: str, known: dict[str, float]) -> Expr | str:
    local: dict[str, Symbol | float] = {}
    for name in set(_IDENT.findall(rhs)):
        local[name] = known[name] if name in known else Symbol(name)
    try:
        value = parse_expr(rhs, local_dict=local)
    except ZeroDivisionError:
        return "residual"
    except (TokenError, SyntaxError, TypeError, ValueError):
        return "malformed"
    if not isinstance(value, Expr):
        return "malformed"
    return value


def _read_rhs(text: str, start: int) -> tuple[str | None, str | None]:
    return _Rhs(text, start).read()


class _Rhs:
    def __init__(self, text: str, start: int) -> None:
        self.text = text
        self.n = len(text)
        self.i = start

    def read(self) -> tuple[str | None, str | None]:
        if self._boundary(self._peek()):
            return None, None
        node = self._expr()
        if node is None or not self._tail_ok():
            return None, "malformed"
        return node, None

    def _expr(self) -> str | None:
        left = self._term()
        if left is None:
            return None
        while True:
            index = self._peek()
            if index >= self.n or self.text[index] not in "+-":
                return left
            op = self.text[index]
            self.i = index + 1
            right = self._term()
            if right is None:
                return None
            left = f"({left}{op}{right})"

    def _term(self) -> str | None:
        left = self._power()
        if left is None:
            return None
        while True:
            op = self._mul()
            if op is None:
                if not self._juxtaposed():
                    return left
                right = self._power()
                if right is None:
                    return None
                left = f"({left}*{right})"
                continue
            right = self._power()
            if right is None:
                return None
            left = f"({left}{op}{right})"

    def _power(self) -> str | None:
        base = self._unary()
        if base is None:
            return None
        index = self._peek()
        if index < self.n and self.text[index] == "^":
            self.i = index + 1
            exp = self._power()
            if exp is None:
                return None
            return f"({base}**{exp})"
        if self.text.startswith("**", index):
            self.i = index + 2
            exp = self._power()
            if exp is None:
                return None
            return f"({base}**{exp})"
        return base

    def _unary(self) -> str | None:
        index = self._peek()
        if index < self.n and self.text[index] in "+-":
            op = self.text[index]
            self.i = index + 1
            inner = self._unary()
            if inner is None:
                return None
            return f"({op}{inner})"
        return self._primary()

    def _primary(self) -> str | None:
        self.i = self._peek()
        if self.i >= self.n or self.text[self.i] in ",;\n":
            return None
        if self.text[self.i] == "(":
            return self._group()
        number = _NUM_TOKEN.match(self.text, self.i)
        if number:
            self.i = number.end()
            return number.group(0)
        ident = _IDENT.match(self.text, self.i)
        if ident:
            self.i = ident.end()
            return ident.group(0)
        return None

    def _group(self) -> str | None:
        self.i += 1
        if self._at(")"):
            return None
        inner = self._expr()
        if inner is None or not self._at(")"):
            return None
        self.i += 1
        return f"({inner})"

    def _at(self, char: str) -> bool:
        index = self._peek()
        if index >= self.n or self.text[index] != char:
            return False
        self.i = index
        return True

    def _mul(self) -> str | None:
        index = self._peek()
        if self.text.startswith("//", index):
            self.i = index + 2
            return "//"
        if self.text.startswith("**", index) or index >= self.n or self.text[index] not in "*/%":
            return None
        self.i = index + 1
        return self.text[index]

    def _juxtaposed(self) -> bool:
        index = self._peek()
        return index < self.n and self.text[index] == "("

    def _tail_ok(self) -> bool:
        start = self.i
        index = self._peek()
        if self._boundary(index):
            return True
        return index > start and (self.text[index].isalpha() or self.text[index] == "_")

    def _boundary(self, index: int) -> bool:
        if index >= self.n or self.text[index] in ",;\n":
            return True
        if self.text[index] != ".":
            return False
        nxt = self.text[index + 1] if index + 1 < self.n else ""
        return not nxt.isdigit()

    def _peek(self) -> int:
        index = self.i
        while index < self.n and self.text[index] in " \t":
            index += 1
        return index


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
    pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(lhs)}\s*=\s*({_NUMBER})")
    return any(abs(float(match.group(1)) - expected) <= tolerance for match in pattern.finditer(text))
