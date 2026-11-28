from __future__ import annotations

import ast
import csv
import io
import json
import math
import re
import threading
import zipfile
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from sympy import N, SympifyError, sympify

CheckName = Literal["units", "residual", "code_column", "file_type", "objective"]

_TOL = 1e-6
_MAX_EQUATION = 200
_PDF_MIN = 64
_IFC_MIN = 64
_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_BOUND = r"[+-]?(?:nan|inf|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"
_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_UNIT_TOKEN = r"[A-Za-z][A-Za-z0-9]*"
_EXPR_CHARS = re.compile(r"^[0-9A-Za-z_+\-*/().,\s^]+$")
_DELIVERABLE = re.compile(r"(?m)^deliverable:\s*(\S+)\s*$")
_TICK_PATH = re.compile(r"`(/[^`\s]+)`")
_PROSE_PATH = re.compile(r"(/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+\.(?:md|txt|pdf|xlsx|docx|pptx|ifc|json|csv))\b")
_INPUT_DIR = re.compile(r"/(?:in|input|inputs|data|brief)(?:/|$)")
_OUTPUT_DIR = re.compile(r"/(?:out|output|deliverables)(?:/|$)")
_INPUT_CUE = re.compile(
    r"(?i)\b(?:based\s+on|is\s+the\s+input|reading|read|input|source|given|attached|provided|"
    r"consult|inspect|using|use|see|review|open|load|check|from|contains|has|holds|lists|defines)\b"
)
_OUTPUT_CUE = re.compile(r"(?i)\b(?:is\s+the\s+(?:deliverable|output)|write|deliver|save|produce|output|create|put)\b")
_TAG_TOKEN = re.compile(r"<(/?)([A-Za-z!][\w:.-]*)([^>]*)>")
_CELL_LINE = re.compile(r"(?i)^(equation:|objective:)")
_ROW_TAGS = frozenset({"row", "tr"})
_CELL_TAGS = frozenset({"c", "td", "th", "tc"})
_BREAK_TAGS = frozenset({"p", "br", "div", "li"})
_MARKUP = frozenset({".html", ".htm", ".xml", ".xhtml", ".svg"})
_SCORED_SUFFIX = frozenset(
    {
        ".md",
        ".txt",
        ".csv",
        ".tsv",
        ".py",
        ".yaml",
        ".yml",
        ".toml",
        ".rst",
        ".tex",
        ".sql",
        ".ini",
        ".cfg",
        ".conf",
        ".log",
        ".sh",
        ".pdf",
        ".xlsx",
        ".docx",
        ".pptx",
        ".ifc",
        ".json",
        ".html",
        ".htm",
        ".xml",
        ".xhtml",
        ".svg",
    }
)
_PUNCT_TAIL = re.compile(r"[\s`'\".,;:()\[\]{}]*$")
_MAX_POW = 12
_EVAL_SEC = 1.0
_UNIT = re.compile(rf"(?m)^unit:\s*({_NAME})\s+({_UNIT_TOKEN})\s*$")
_RESIDUAL = re.compile(r"(?m)^residual:\s*required\s*$")
_CODE = re.compile(rf"(?m)^code:\s*({_NAME})\s+({_BOUND})\s+({_BOUND})\s*$", re.IGNORECASE)
_QUANTITY = re.compile(rf"(?<![A-Za-z0-9_])({_NAME})\s*[:=]\s*{_NUMBER}\s+({_UNIT_TOKEN})(?![A-Za-z0-9_])")
_EQUATION = re.compile(r"(?m)^equation:\s*(.+?)\s*$")
_OBJECTIVE = re.compile(rf"(?m)^objective:\s*({_BOUND})\s*$", re.IGNORECASE)
_STAMPS = frozenset(
    {
        b"# draft\n",
        b"%PDF-1.4\n",
        b"{}\n",
        b"column\n",
        b"ISO-10303-21;\n",
        b"",
    }
)
_OOXML = {
    ".xlsx": ("xl/workbook.xml", b"spreadsheetml.sheet"),
    ".docx": ("word/document.xml", b"wordprocessingml.document"),
    ".pptx": ("ppt/presentation.xml", b"presentationml.presentation"),
}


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
    objective: float | None


@dataclass(frozen=True)
class Sealed:
    objective: float | None
    files: tuple[tuple[str, bytes], ...]


def parse_obligations(instruction: str, workdir: str) -> Obligations:
    paths: list[str] = []
    for raw in _DELIVERABLE.findall(instruction):
        _add_path(paths, raw, workdir)
    if not paths:
        for raw in _TICK_PATH.findall(instruction):
            _add_loose_path(paths, instruction, raw, workdir)
        for raw in _PROSE_PATH.findall(instruction):
            _add_loose_path(paths, instruction, raw, workdir)
    if not paths:
        fallback = _resolve("out/draft.md", workdir)
        paths.append(fallback or f"{workdir.rstrip('/')}/out/draft.md")
    units = tuple(UnitNeed(symbol, unit) for symbol, unit in _UNIT.findall(instruction))
    codes = tuple(CodeNeed(column, float(lo), float(hi)) for column, lo, hi in _CODE.findall(instruction))
    return Obligations(files=tuple(paths), units=units, residual=_RESIDUAL.search(instruction) is not None, codes=codes)


def verify_draft(files: Mapping[str, bytes | None], obligations: Obligations) -> Report:
    failures: list[Failure] = []
    passes = 0
    texts = _texts(files)
    for path, _text in texts:
        passes += 1
        failure = _file_type(path, files.get(path))
        if failure is not None:
            failures.append(failure)
    fallback = texts[0][0] if texts else "-"
    for need in obligations.units:
        passes += 1
        failures.extend(_unit_failures(texts, need, fallback))
    if obligations.residual or any(_EQUATION.search(text) for _path, text in texts):
        passes += 1
        failures.extend(_residual_failures(texts, obligations.residual, fallback))
    for need in obligations.codes:
        passes += 1
        failures.extend(_code_failures(texts, need, fallback))
    objective_failures, objective = _objective(texts)
    failures.extend(objective_failures)
    return Report(tuple(failures), passes, objective)


def advance(
    sealed: Sealed | None, *, objective: float | None, files: tuple[tuple[str, bytes], ...]
) -> tuple[Sealed, str]:
    fresh = Sealed(objective, files)
    if sealed is None:
        return fresh, "seal"
    if _higher(objective, sealed.objective):
        return fresh, "keep"
    return sealed, "reject"


def _higher(new: float | None, old: float | None) -> bool:
    if new is None:
        return False
    if old is None:
        return True
    return new > old


def _add_path(paths: list[str], raw: str, workdir: str) -> None:
    resolved = _resolve(raw, workdir)
    if resolved and resolved not in paths:
        paths.append(resolved)


def _resolve(path: str, workdir: str) -> str | None:
    raw = path.replace("\\", "/")
    root = workdir.rstrip("/") or "/"
    if "\x00" in raw:
        return None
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
    if full.startswith(f"{root}/"):
        return full
    return None


def _texts(files: Mapping[str, bytes | None]) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for path, data in files.items():
        rows.append((path, "" if data is None else deliverable_text(path, data)))
    return rows


def deliverable_text(path: str, data: bytes) -> str:
    suffix = Path(path).suffix.lower()
    if suffix in _OOXML:
        members = _zip_members(data)
        if members is None:
            return ""
        raw = "\n".join(item.decode("utf-8", errors="replace") for item in members.values())
        return _markup_text(raw)
    if suffix == ".pdf":
        return _pdf_visible(_pdf_text(data))
    try:
        raw = data.decode("utf-8")
    except UnicodeDecodeError:
        raw = data.decode("latin-1", errors="replace")
    if suffix in _MARKUP:
        return _markup_text(raw)
    return raw


class _Mark:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.table: list[str] = []
        self.seen: list[str] = []
        self.row: list[str] | None = None
        self.raw: list[str] = []
        self.cell: list[str] | None = None

    def render(self, text: str) -> str:
        cursor = 0
        for match in _TAG_TOKEN.finditer(text):
            self.take(text[cursor : match.start()])
            cursor = match.end()
            name = match.group(2).rsplit(":", 1)[-1].lower()
            empty = match.group(3).rstrip().endswith("/")
            self.tag(bool(match.group(1)), name, empty)
        self.take(text[cursor:])
        if self.row is not None:
            self.finish_row()
        self.flush()
        self.lines.extend(self.seen)
        return "\n".join(self.lines)

    def flush(self) -> None:
        if self.table:
            self.lines.extend(self.table)
            self.table.clear()

    def take(self, chunk: str) -> None:
        if self.cell is not None:
            self.cell.append(chunk)
        elif self.row is not None:
            self.raw.append(chunk)
        else:
            self.loose(chunk)

    def loose(self, chunk: str) -> None:
        self.flush()
        self.lines.extend(line.strip() for line in chunk.splitlines() if line.strip())

    def finish_row(self) -> None:
        if self.cell is not None and self.row is not None:
            self.row.append("".join(self.cell))
            self.cell = None
        if self.row:
            csv_line = _plain_row(self.row)
            if csv_line is not None:
                self.table.append(csv_line)
            for item in self.row:
                self.seen.extend(line.strip() for line in item.splitlines() if line.strip())
        else:
            self.loose("".join(self.raw))
        self.row = None
        self.raw = []

    def tag(self, closing: bool, name: str, empty: bool) -> None:
        if name in _BREAK_TAGS:
            self.take("\n")
        if empty and name in _CELL_TAGS and self.row is not None:
            if self.cell is not None:
                self.row.append("".join(self.cell))
                self.cell = None
            self.row.append("")
            return
        if name in _ROW_TAGS and not closing and not empty:
            if self.row is not None:
                self.finish_row()
            self.row = []
            self.raw = []
        elif name in _ROW_TAGS and closing and self.row is not None:
            self.finish_row()
        elif name in _CELL_TAGS and not closing and self.row is not None:
            if self.cell is not None:
                self.row.append("".join(self.cell))
            self.cell = []
        elif name in _CELL_TAGS and closing and self.cell is not None and self.row is not None:
            self.row.append("".join(self.cell))
            self.cell = None


def _markup_text(text: str) -> str:
    return _Mark().render(text)


def _plain_row(cells: list[str]) -> str | None:
    flat: list[str] = []
    for item in cells:
        bits = [line.strip() for line in item.splitlines() if line.strip()]
        if len(bits) > 1 or (bits and _CELL_LINE.match(bits[0])):
            return None
        flat.append(bits[0] if bits else "")
    if len(flat) < 2:
        return None
    return ",".join(flat)


def _pdf_visible(text: str) -> str:
    literals = _pdf_operands(text)
    if not literals:
        return text
    return text + "\n" + "\n".join(literals)


def _pdf_operands(text: str) -> list[str]:
    found: list[str] = []
    for match in re.finditer(r"(?i)\)\s*Tj\b", text):
        literal = _string_ending_at(text, match.start())
        if literal is not None:
            found.append(literal)
    for match in re.finditer(r"(?i)\]\s*TJ\b", text):
        line = _tj_line(text, match.start())
        if line:
            found.append(line)
    return found


def _tj_line(text: str, end: int) -> str | None:
    start = _array_open(text, end)
    if start is None:
        return None
    parts = _array_strings(text[start + 1 : end])
    if not parts:
        return None
    return _assemble_show(parts)


def _array_open(text: str, close: int) -> int | None:
    index = close - 1
    depth = 0
    while index >= 0:
        char = text[index]
        if char == ")" and not _escaped(text, index):
            index = _literal_open(text, index) - 1
            continue
        if char == ">":
            if index > 0 and text[index - 1] == ">":
                index -= 2
                continue
            index = _hex_open(text, index) - 1
            continue
        if char == "]":
            depth += 1
        elif char == "[":
            if depth == 0:
                return index
            depth -= 1
        index -= 1
    return None


def _literal_open(text: str, close: int) -> int:
    depth = 1
    index = close - 1
    while index >= 0:
        if text[index] == ")" and not _escaped(text, index):
            depth += 1
        elif text[index] == "(" and not _escaped(text, index):
            depth -= 1
            if depth == 0:
                return index
        index -= 1
    return 0


def _hex_open(text: str, close: int) -> int:
    index = text.rfind("<", 0, close)
    if index < 0:
        return 0
    return index


def _array_strings(body: str) -> list[str]:
    found: list[str] = []
    index = 0
    while index < len(body):
        char = body[index]
        if char == "(":
            literal, index = _one_pdf_string(body, index)
            if literal is not None:
                found.append(literal)
            continue
        if char == "<" and not body.startswith("<<", index):
            literal, index = _hex_string(body, index)
            if literal:
                found.append(literal)
            continue
        index += 1
    return found


def _hex_string(body: str, start: int) -> tuple[str | None, int]:
    end = body.find(">", start + 1)
    if end < 0:
        return None, start + 1
    raw = re.sub(r"\s+", "", body[start + 1 : end])
    if len(raw) % 2:
        raw += "0"
    try:
        return bytes.fromhex(raw).decode("latin-1"), end + 1
    except ValueError:
        return None, end + 1


def _assemble_show(parts: list[str]) -> str:
    return "".join(parts)


def _string_ending_at(text: str, close: int) -> str | None:
    depth = 0
    index = close
    while index >= 0:
        if text[index] == ")" and not _escaped(text, index):
            depth += 1
        elif text[index] == "(" and not _escaped(text, index):
            depth -= 1
            if depth == 0:
                literal, _end = _one_pdf_string(text, index)
                return literal
        index -= 1
    return None


def _escaped(text: str, index: int) -> bool:
    slashes = 0
    cursor = index - 1
    while cursor >= 0 and text[cursor] == "\\":
        slashes += 1
        cursor -= 1
    return slashes % 2 == 1


def _one_pdf_string(chunk: str, start: int) -> tuple[str | None, int]:
    chars: list[str] = []
    depth = 1
    index = start + 1
    while index < len(chunk) and depth:
        char = chunk[index]
        if char == "\\":
            if index + 1 >= len(chunk):
                return None, start + 1
            chars.append({"n": "\n", "r": "\r", "t": "\t"}.get(chunk[index + 1], chunk[index + 1]))
            index += 2
            continue
        if char == "(":
            depth += 1
            chars.append(char)
        elif char == ")":
            depth -= 1
            if depth:
                chars.append(char)
        else:
            chars.append(char)
        index += 1
    if depth:
        return None, start + 1
    return "".join(chars), index


def _add_loose_path(paths: list[str], instruction: str, raw: str, workdir: str) -> None:
    if not Path(raw).suffix or _input_path(instruction, raw):
        return
    _add_path(paths, raw, workdir)


def _input_path(instruction: str, raw: str) -> bool:
    normalized = raw.replace("\\", "/")
    if _OUTPUT_DIR.search(normalized):
        return False
    if _INPUT_DIR.search(normalized):
        return True
    index = instruction.find(raw)
    if index < 0:
        return False
    if _governing_role(instruction, index, len(raw)) == "input":
        return True
    return Path(normalized).suffix.lower() not in _SCORED_SUFFIX


def _governing_role(instruction: str, index: int, length: int) -> str | None:
    start, end = _clause_span(instruction, index)
    before = _closest_role(instruction[start:index], side="before")
    if before is not None:
        return before
    nxt = _next_path(instruction, index, length)
    stop = end if nxt is None or nxt > end else nxt
    gap = instruction[index + length : stop]
    if nxt is None or nxt > end:
        return _closest_role(gap, side="after")
    return _closest_role(_drop_introducer(gap), side="after")


def _clause_span(instruction: str, index: int) -> tuple[int, int]:
    spans = _path_spans(instruction)

    def inside(pos: int) -> bool:
        return any(start <= pos < end for start, end in spans)

    start = 0
    for pos, char in enumerate(instruction):
        if pos >= index:
            break
        if not inside(pos) and _clause_break(instruction, pos, char):
            start = pos + 1
    end = len(instruction)
    for pos in range(index, len(instruction)):
        char = instruction[pos]
        if not inside(pos) and _clause_break(instruction, pos, char):
            end = pos
            break
    return start, end


def _clause_break(instruction: str, pos: int, char: str) -> bool:
    if char in ";\n":
        return True
    if char != ".":
        return False
    nxt = instruction[pos + 1] if pos + 1 < len(instruction) else ""
    prev = instruction[pos - 1] if pos else ""
    if prev.isdigit() and nxt.isdigit():
        return False
    return nxt == "" or nxt.isspace()


def _next_path(instruction: str, index: int, length: int) -> int | None:
    for start, _end in _path_spans(instruction):
        if start >= index + length:
            return start
    return None


def _path_spans(instruction: str) -> list[tuple[int, int]]:
    spans = [(match.start(1), match.end(1)) for match in _TICK_PATH.finditer(instruction)]
    spans.extend((match.start(), match.end()) for match in _PROSE_PATH.finditer(instruction))
    spans.sort()
    return spans


def _drop_introducer(text: str) -> str:
    matches = [*_INPUT_CUE.finditer(text), *_OUTPUT_CUE.finditer(text)]
    if not matches:
        return text
    last = max(matches, key=lambda item: item.end())
    if _PUNCT_TAIL.fullmatch(text[last.end() :]):
        return text[: last.start()]
    return text


def _closest_role(text: str, *, side: str) -> str | None:
    best: tuple[int, str] | None = None
    for label, pattern in (("input", _INPUT_CUE), ("output", _OUTPUT_CUE)):
        for match in pattern.finditer(text):
            distance = len(text) - match.end() if side == "before" else match.start()
            if best is None or distance < best[0]:
                best = (distance, label)
    if best is None:
        return None
    return best[1]


def _unit_failures(texts: list[tuple[str, str]], need: UnitNeed, fallback: str) -> tuple[Failure, ...]:
    failures: list[Failure] = []
    seen = False
    expected = _DIMENSIONS.get(need.unit)
    for path, text in texts:
        for symbol, unit in _QUANTITY.findall(text):
            if symbol != need.symbol:
                continue
            seen = True
            actual = _DIMENSIONS.get(unit)
            if expected is None or actual is None or expected != actual:
                detail = f"{need.symbol} declared {unit}, instruction requires {need.unit}"
                failures.append(Failure("units", path, detail))
    if failures:
        return tuple(failures)
    if not seen:
        return (Failure("units", fallback, f"{need.symbol} missing"),)
    return ()


def _residual_failures(texts: list[tuple[str, str]], required: bool, fallback: str) -> tuple[Failure, ...]:
    failures: list[Failure] = []
    found = False
    for path, text in texts:
        for expr in (match.group(1) for match in _EQUATION.finditer(text)):
            found = True
            problem = _residual_problem(expr)
            if problem is not None:
                failures.append(Failure("residual", path, problem))
    if failures:
        return tuple(failures)
    if not found and required:
        return (Failure("residual", fallback, "equation missing"),)
    return ()


def _residual_problem(expr: str) -> str | None:
    found = _read_expr(expr)
    if found is None or found.names or not found.pow_ok:
        return f"equation residual failed: {expr}"
    if found.operators == 0 or not any(abs(item) > _TOL for item in found.numbers):
        bare = found.operators == 0 and found.numbers and abs(found.numbers[0]) > _TOL
        if not bare:
            return f"equation residual is vacuous: {expr}"
    value = _eval_residual(expr)
    if value is None:
        return f"equation residual failed: {expr}"
    if math.isfinite(value.real) and math.isfinite(value.imag) and abs(value.real) <= _TOL and abs(value.imag) <= _TOL:
        return None
    return f"equation residual failed: {expr}"


def _eval_residual(expr: str) -> complex | None:
    box: list[object] = []

    def work() -> None:
        try:
            box.append(complex(N(sympify(expr))))
        except (SympifyError, TypeError, ValueError, OverflowError, ZeroDivisionError) as exc:
            box.append(exc)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(_EVAL_SEC)
    if thread.is_alive() or not box or isinstance(box[0], Exception):
        return None
    value = box[0]
    if isinstance(value, complex):
        return value
    return None


@dataclass
class _Expr:
    names: list[str]
    numbers: list[float]
    operators: int
    pow_ok: bool = True


def _read_expr(expr: str) -> _Expr | None:
    if len(expr) > _MAX_EQUATION or _EXPR_CHARS.fullmatch(expr) is None or "__" in expr:
        return None
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None
    found = _Expr([], [], 0)
    if not _walk(tree, found):
        return None
    return found


def _walk(node: ast.AST, found: _Expr) -> bool:
    if isinstance(node, ast.Expression):
        return _walk(node.body, found)
    if isinstance(node, ast.Constant):
        return _take_number(node, found)
    if isinstance(node, ast.Name):
        return _take_name(node, found)
    if isinstance(node, ast.UnaryOp):
        return isinstance(node.op, ast.UAdd | ast.USub) and _walk(node.operand, found)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add | ast.Sub | ast.Mult | ast.Div | ast.Pow):
        if isinstance(node.op, ast.Pow) and not _power_allowed(node):
            found.pow_ok = False
        found.operators += 1
        return _walk(node.left, found) and _walk(node.right, found)
    return False


def _power_allowed(node: ast.BinOp) -> bool:
    if _contains_pow(node.left):
        return False
    value = _signed_constant(node.right)
    return value is not None and abs(value) <= _MAX_POW


def _contains_pow(node: ast.AST) -> bool:
    if isinstance(node, ast.UnaryOp):
        return _contains_pow(node.operand)
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Pow):
            return True
        return _contains_pow(node.left) or _contains_pow(node.right)
    return False


def _signed_constant(node: ast.AST) -> float | None:
    sign = 1.0
    while isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd | ast.USub):
        if isinstance(node.op, ast.USub):
            sign *= -1
        node = node.operand
    if not isinstance(node, ast.Constant) or isinstance(node.value, bool):
        return None
    if not isinstance(node.value, int | float) or not math.isfinite(float(node.value)):
        return None
    return sign * float(node.value)


def _take_number(node: ast.Constant, found: _Expr) -> bool:
    if isinstance(node.value, bool) or not isinstance(node.value, int | float):
        return False
    if isinstance(node.value, float) and not math.isfinite(node.value):
        return False
    found.numbers.append(float(node.value))
    return True


def _take_name(node: ast.Name, found: _Expr) -> bool:
    if not node.id.isidentifier() or node.id.startswith("_"):
        return False
    found.names.append(node.id)
    return True


def _code_failures(texts: list[tuple[str, str]], need: CodeNeed, fallback: str) -> tuple[Failure, ...]:
    if not math.isfinite(need.lo) or not math.isfinite(need.hi):
        return (Failure("code_column", fallback, f"{need.column} bounds are not finite"),)
    saw = False
    for path, text in texts:
        rows = _table(text, need.column)
        if rows is None:
            continue
        saw = True
        failure = _column_values(path, rows, need)
        if failure is not None:
            return (failure,)
    if not saw:
        return (Failure("code_column", fallback, f"column {need.column} missing"),)
    return ()


def _column_values(path: str, rows: list[list[str]], need: CodeNeed) -> Failure | None:
    index = rows[0].index(need.column)
    if len(rows) == 1:
        return Failure("code_column", path, f"{need.column} missing a value")
    for row in rows[1:]:
        if index >= len(row) or row[index] == "":
            return Failure("code_column", path, f"{need.column} missing a value")
        try:
            value = float(row[index])
        except ValueError:
            return Failure("code_column", path, f"{need.column} value {row[index]} is not a number")
        if not math.isfinite(value):
            return Failure("code_column", path, f"{need.column} is not finite")
        if value < need.lo or value > need.hi:
            shown = f"{need.column}={value:g} outside [{need.lo:g}, {need.hi:g}]"
            return Failure("code_column", path, shown)
    return None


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


def _objective(texts: list[tuple[str, str]]) -> tuple[tuple[Failure, ...], float | None]:
    failures: list[Failure] = []
    primary: float | None = None
    for index, (path, text) in enumerate(texts):
        value, failure = _one_objective(path, text)
        if failure is not None:
            failures.append(failure)
        elif index == 0:
            primary = value
    return tuple(failures), primary


def _one_objective(path: str, text: str) -> tuple[float | None, Failure | None]:
    found = _OBJECTIVE.findall(text)
    if not found:
        return None, None
    values: list[float] = []
    for raw in found:
        try:
            value = float(raw)
        except ValueError:
            return None, Failure("objective", path, f"objective is not positive: {raw}")
        if not math.isfinite(value) or value <= 0:
            return None, Failure("objective", path, f"objective is not positive: {raw}")
        values.append(value)
    if any(item != values[0] for item in values):
        return None, Failure("objective", path, "objective lines disagree")
    return values[0], None


def _file_type(path: str, data: bytes | None) -> Failure | None:
    if data is None:
        return Failure("file_type", path, "file missing")
    if data in _STAMPS or (Path(path).suffix.lower() == ".json" and data.strip() in {b"{}", b""}):
        return Failure("file_type", path, "placeholder")
    suffix = Path(path).suffix.lower()
    return _FILE_CHECKS.get(suffix, _text)(path, data)


def _pdf(path: str, data: bytes) -> Failure | None:
    if not data.startswith(b"%PDF-"):
        return Failure("file_type", path, "pdf header missing")
    if len(data) < _PDF_MIN or b"%%EOF" not in data or b" obj" not in data:
        return Failure("file_type", path, "pdf structure missing")
    return None


def _office(path: str, data: bytes) -> Failure | None:
    suffix = Path(path).suffix.lower()
    kind = suffix.lstrip(".")
    members = _zip_members(data)
    if members is None:
        return Failure("file_type", path, f"{kind} package unreadable")
    part, token = _OOXML[suffix]
    types = members.get("[Content_Types].xml")
    if types is None or token not in types or part not in members or not members[part]:
        return Failure("file_type", path, f"{kind} content type missing")
    return None


def _ifc(path: str, data: bytes) -> Failure | None:
    if not data.startswith(b"ISO-10303-21"):
        return Failure("file_type", path, "ifc header missing")
    if len(data) < _IFC_MIN or b"DATA;" not in data or b"END-ISO-10303-21" not in data:
        return Failure("file_type", path, "ifc structure missing")
    return None


def _json_file(path: str, data: bytes) -> Failure | None:
    try:
        json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return Failure("file_type", path, "json parse failed")
    return None


def _zip_members(data: bytes) -> dict[str, bytes] | None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            if package.testzip() is not None:
                return None
            members = {info.filename: package.read(info) for info in package.infolist() if not info.is_dir()}
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        RuntimeError,
        ValueError,
        EOFError,
        zlib.error,
        NotImplementedError,
        OSError,
    ):
        return None
    if not members:
        return None
    return members


def _pdf_text(data: bytes) -> str:
    pieces = [data.decode("latin-1", errors="replace")]
    for match in re.finditer(rb"stream\r?\n", data):
        obj_at = data.rfind(b"obj", 0, match.start())
        prior = data[obj_at if obj_at >= 0 else 0 : match.start()]
        if b"FlateDecode" not in prior:
            continue
        start = match.end()
        length = _stream_length(data, prior)
        blob = data[start : start + length] if length is not None else None
        text = _inflate_stream(data, start, blob)
        if text is not None:
            pieces.append(text)
    return "\n".join(pieces)


def _inflate_stream(data: bytes, start: int, blob: bytes | None) -> str | None:
    chunks = [blob] if blob else []
    end = data.find(b"endstream", start)
    if end >= 0:
        chunks.append(data[start:end].rstrip(b"\r\n"))
    for chunk in chunks:
        if not chunk:
            continue
        try:
            return zlib.decompress(chunk).decode("latin-1", errors="replace")
        except zlib.error:
            continue
    return None


def _stream_length(data: bytes, prior: bytes) -> int | None:
    matches = list(re.finditer(rb"/Length\s+(\d+)(?:\s+(\d+)\s+R\b)?", prior))
    if not matches:
        return None
    last = matches[-1]
    number = int(last.group(1))
    generation = last.group(2)
    if generation is None:
        return number
    return _pdf_int_object(data, number, int(generation))


def _pdf_int_object(data: bytes, number: int, generation: int) -> int | None:
    match = re.search(rb"(?<![0-9])%d %d obj\b" % (number, generation), data)
    if match is None:
        return None
    end = data.find(b"endobj", match.end())
    if end < 0:
        return None
    digits = re.search(rb"(\d+)", data[match.end() : end])
    if digits is None:
        return None
    return int(digits.group(1))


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
    ".pptx": _office,
    ".ifc": _ifc,
    ".json": _json_file,
    ".csv": _csv,
}
