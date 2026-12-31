"""Pure deliverable gates. evaluate runs every gate."""

from __future__ import annotations

import importlib
import io
import itertools
import math
import re
import signal
import threading
import warnings
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from tokenize import NAME, NUMBER, OP, TokenError
from typing import NamedTuple, cast

from sympy import (
    Abs,
    Add,
    Basic,
    Expr,
    Float,
    Function,
    Integer,
    Mul,
    Number,
    Pow,
    Rational,
    Symbol,
)
from sympy.core.function import FunctionClass, UndefinedFunction
from sympy.core.parameters import evaluate as evaluate_mode
from sympy.parsing.sympy_parser import (
    convert_xor,
    implicit_multiplication,
    parse_expr,
    standard_transformations,
)
from sympy.utilities.exceptions import SymPyDeprecationWarning

from ple_arena.harnesses.constraint_ledger.ledger import Ledger

_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_UNUM = re.compile(r"(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?")
_LHS = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*=")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NOT_MATH = {
    "Function",
    "WildFunction",
    "And",
    "Or",
    "Not",
    "Xor",
    "Nand",
    "Nor",
    "Implies",
    "Equivalent",
    "ITE",
}
_HELPERS = {
    "Add",
    "Mul",
    "Pow",
    "Integer",
    "Float",
    "Rational",
    "Symbol",
    "Function",
    "Number",
    "_FloorDiv",
}
_KEYWORDS = {"True", "False", "None"}
_MAGNITUDE_CAP = 10_000
_GROWTH_CAP = 1_000
_EVAL_BUDGET_S = 0.5
_EVAL_RETRY_S = 0.05
# Static pass reads a direct literal. _force reapplies the same caps to a computed magnitude.
_GROWTH_NAMES = (
    "bell",
    "bernoulli",
    "catalan",
    "digamma",
    "euler",
    "factorial",
    "factorial2",
    "fibonacci",
    "gamma",
    "genocchi",
    "harmonic",
    "loggamma",
    "lowergamma",
    "lucas",
    "polygamma",
    "primepi",
    "subfactorial",
    "trigamma",
    "uppergamma",
    "zeta",
)
_GROWTH: dict[str, int] = dict.fromkeys(_GROWTH_NAMES, _GROWTH_CAP)


def _math_functions() -> dict[str, Callable[..., Expr]]:
    module = importlib.import_module("sympy")
    found: dict[str, Callable[..., Expr]] = {}
    exported = cast(tuple[str, ...], getattr(module, "__all__"))  # noqa: B009
    for name in exported:
        if name in _NOT_MATH or name.endswith("Transform"):
            continue
        obj = getattr(module, name, None)
        if isinstance(obj, FunctionClass):
            found[name] = obj
    found["sqrt"] = cast(Callable[..., Expr], getattr(module, "sqrt"))  # noqa: B009
    found["cbrt"] = cast(Callable[..., Expr], getattr(module, "cbrt"))  # noqa: B009
    found["ln"] = found["log"]
    found["abs"] = found["Abs"]
    return found


class _FloorDiv(Function):
    @classmethod
    def eval(cls, *_args: Expr) -> None:
        return None


_MATH = _math_functions()
_GLOBALS: dict[str, object] = {
    "__builtins__": {},
    "Add": Add,
    "Mul": Mul,
    "Pow": Pow,
    "Integer": Integer,
    "Float": Float,
    "Rational": Rational,
    "Symbol": Symbol,
    "Function": Function,
    "_FloorDiv": _FloorDiv,
}
_GLOBALS.update(_MATH)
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
    assigned = {lhs for lhs, _rhs in parts}
    pending = parts
    moved = True
    while moved and pending:
        moved = False
        rest: list[tuple[str, str]] = []
        for lhs, rhs in pending:
            kind, value = _classify(rhs, known, assigned)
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


def _classify(rhs: str, known: dict[str, float], assigned: set[str]) -> tuple[str, float | None]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", SymPyDeprecationWarning)
            value = _parsed_expr(rhs, known, assigned)
            if isinstance(value, str):
                return value, None
            if value.free_symbols or _undefined(value):
                return "symbol", None
            if _over_cap(value):
                return "residual", None
            return _timed(lambda: _resolved(_force(value)))
    except Exception:
        return "residual", None


def _as_number(value: Expr) -> tuple[str, float | None]:
    if value.free_symbols or _undefined(value):
        return "symbol", None
    if value.is_finite is False:
        return "residual", None
    number = float(value)
    if not math.isfinite(number):
        return "residual", None
    return "value", number


def _resolved(expr: Basic) -> tuple[str, float | None]:
    if not isinstance(expr, Expr):
        return "malformed", None
    if expr.free_symbols or _undefined(expr):
        return "symbol", None
    if not isinstance(expr, Number):
        evaluated = expr.evalf()
        if isinstance(evaluated, Expr):
            expr = evaluated
        if not isinstance(expr, Expr) or expr.free_symbols or _undefined(expr):
            return "symbol", None
    return _as_number(expr)


class _EvalTimeout(BaseException):
    pass


def _timed[T](compute: Callable[[], T]) -> T:
    if threading.current_thread() is not threading.main_thread():
        return compute()

    active = False

    def handler(signum: int, frame: object) -> None:
        del signum, frame
        if active:
            raise _EvalTimeout

    remaining, interval = signal.setitimer(signal.ITIMER_REAL, 0)
    previous = signal.signal(signal.SIGALRM, handler)
    try:
        try:
            active = True
            # Repeat briefly after the budget so a SIGALRM swallowed inside a
            # __del__ finalizer still aborts compute() instead of hanging.
            signal.setitimer(signal.ITIMER_REAL, _EVAL_BUDGET_S, _EVAL_RETRY_S)
            return compute()
        finally:
            active = False
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
            if remaining:
                signal.setitimer(signal.ITIMER_REAL, remaining, interval)
    except _EvalTimeout as exc:
        raise TimeoutError from exc


class _OverCapError(Exception):
    pass


def _force(expr: Basic) -> Basic:
    if isinstance(expr, _FloorDiv):
        left, right = (_force(arg) for arg in expr.args)
        if not isinstance(left, Expr) or not isinstance(right, Expr):
            return expr
        return left // right
    if not isinstance(expr, Expr) or not expr.args:
        return expr
    args = tuple(_force(arg) if isinstance(arg, Basic) else arg for arg in expr.args)
    _refuse_computed(expr, args)
    if isinstance(expr, Abs) and not all(isinstance(arg, Number) for arg in args):
        return expr.func(*args, evaluate=False)
    return expr.func(*args)


def _refuse_computed(expr: Expr, args: tuple[Basic, ...]) -> None:
    if isinstance(expr, Pow) and len(args) == 2:
        if _exponent_over(_held_magnitude(args[0]), _held_magnitude(args[1])):
            raise _OverCapError
        return
    limit = _GROWTH.get(getattr(expr.func, "__name__", ""))
    if limit is None:
        return
    for arg in args:
        magnitude = _held_magnitude(arg)
        if magnitude is not None and magnitude > limit:
            raise _OverCapError


def _exponent_over(base: float | None, exponent: float | None) -> bool:
    if base is None or exponent is None:
        return False
    if not math.isfinite(base) or not math.isfinite(exponent):
        return True
    magnitude = abs(base)
    if magnitude in {0, 1}:
        return False
    # |log10(result)|. A unit base stays. A fractional base is the same cap.
    return abs(exponent) * abs(math.log10(magnitude)) > _MAGNITUDE_CAP


def _magnitude_core(expr: Expr) -> Expr:
    while isinstance(expr, Abs) and len(expr.args) == 1 and isinstance(expr.args[0], Expr):
        expr = expr.args[0]
    if (
        isinstance(expr, Mul)
        and len(expr.args) == 2
        and isinstance(expr.args[0], Number)
        and expr.args[0] == -1
        and isinstance(expr.args[1], Expr)
    ):
        return expr.args[1]
    return expr


def _held_magnitude(expr: Basic) -> float | None:
    if not isinstance(expr, Expr) or expr.free_symbols:
        return None
    expr = _magnitude_core(expr)
    try:
        number = expr if isinstance(expr, Number) else expr.evalf()
        if not isinstance(number, Number):
            return None
        magnitude = abs(float(number))
    except Exception:
        return math.inf
    if math.isnan(magnitude):
        return None
    return magnitude


def _undefined(value: Expr) -> bool:
    return any(isinstance(atom.func, UndefinedFunction) for atom in value.atoms(Function))


def _parsed_expr(rhs: str, known: dict[str, float], assigned: set[str]) -> Expr | str:
    if any(_called(rhs, name) for name in _KEYWORDS):
        return "malformed"
    local = _bindings(rhs, known, assigned)
    try:
        with warnings.catch_warnings(), evaluate_mode(False):
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", SymPyDeprecationWarning)
            value = parse_expr(
                rhs,
                local_dict=local,
                global_dict=dict(_GLOBALS),
                transformations=_TRANSFORMS,
                evaluate=False,
            )
        return _expr(value)
    except ZeroDivisionError:
        return "residual"
    except (OverflowError, ValueError, MemoryError, RecursionError):
        return "residual"
    except (TokenError, SyntaxError, TypeError, NameError, IndexError):
        return "malformed"


def _bindings(rhs: str, known: dict[str, float], assigned: set[str]) -> dict[str, object]:
    local: dict[str, object] = {}
    for name in set(_IDENT.findall(rhs)):
        if name in _KEYWORDS:
            continue
        bound = _bound(name, rhs, known, assigned)
        if bound is not None:
            local[name] = bound
    return local


def _bound(name: str, rhs: str, known: dict[str, float], assigned: set[str]) -> object | None:
    if name in known:
        return Float(known[name])
    if name in assigned:
        return Symbol(name)
    if name in _MATH and _called(rhs, name):
        return None
    if _called(rhs, name):
        return Function(name)
    return Symbol(name)


def _expr(value: object) -> Expr | str:
    if isinstance(value, bool) or value is None:
        return "malformed"
    if isinstance(value, int | float):
        return Float(value)
    if not isinstance(value, Expr):
        return "malformed"
    return value


def _shield(
    tokens: list[tuple[int, str]],
    local_dict: dict[str, object],
    global_dict: dict[str, object],
) -> list[tuple[int, str]]:
    del global_dict
    return _rename(tokens, local_dict, _HELPERS)


def _bare_called(
    tokens: list[tuple[int, str]],
    local_dict: dict[str, object],
    global_dict: dict[str, object],
) -> list[tuple[int, str]]:
    del global_dict
    result: list[tuple[int, str]] = []
    if not tokens:
        return tokens
    for token, nxt in itertools.pairwise(tokens):
        name = token[1]
        bound = local_dict.get(name)
        bare_math = name in _MATH and name not in local_dict
        bare_call = isinstance(bound, FunctionClass) and name not in _MATH
        if token[0] == NAME and nxt != (OP, "(") and (bare_math or bare_call):
            alias = f"__bare_{name}"
            local_dict.setdefault(alias, Symbol(name))
            result.append((NAME, alias))
        else:
            result.append(token)
    result.append(tokens[-1])
    return result


def _rename(
    tokens: list[tuple[int, str]],
    local_dict: dict[str, object],
    names: set[str],
) -> list[tuple[int, str]]:
    result: list[tuple[int, str]] = []
    if not tokens:
        return tokens
    for token, nxt in itertools.pairwise(tokens):
        if token[0] == NAME and token[1] in names:
            alias = f"__call_{token[1]}" if nxt == (OP, "(") else f"__bare_{token[1]}"
            if nxt == (OP, "("):
                local_dict[alias] = Function(alias)
            else:
                local_dict.setdefault(alias, Symbol(token[1]))
            result.append((NAME, alias))
        else:
            result.append(token)
    result.append(tokens[-1])
    return result


def _over_cap(expr: Expr) -> bool:
    for power in expr.atoms(Pow):
        if power.free_symbols:
            continue
        if _power_too_big(power):
            return True
    for call in expr.atoms(Function):
        if isinstance(call.func, UndefinedFunction):
            continue
        limit = _GROWTH.get(getattr(call.func, "__name__", ""))
        if limit is None:
            continue
        for arg in call.args:
            if arg.free_symbols:
                continue
            magnitude = _abs_number(arg)
            if magnitude is not None and magnitude > limit:
                return True
    return False


def _power_too_big(power: Pow) -> bool:
    return _exponent_over(_abs_number(power.base), _abs_number(power.exp))


def _abs_number(expr: Basic) -> float | None:
    value = _literal_value(expr)
    if value is None or math.isnan(value):
        return None
    return abs(value)


def _literal_value(expr: Basic) -> float | None:
    if not isinstance(expr, Expr) or expr.free_symbols or expr.has(Function):
        return None
    try:
        return _literal_node(expr)
    except Exception:
        return None


def _literal_node(expr: Expr) -> float | None:
    if isinstance(expr, Number):
        return float(expr)
    if isinstance(expr, Pow):
        return _literal_power(expr)
    if isinstance(expr, Add):
        return _literal_fold(expr.args, 0.0, lambda total, part: total + part)
    if isinstance(expr, Mul):
        return _literal_fold(expr.args, 1.0, lambda total, part: total * part)
    return None


def _literal_power(expr: Pow) -> float | None:
    base = _literal_value(expr.base)
    exponent = _literal_value(expr.exp)
    if base is None or exponent is None:
        return None
    if abs(exponent) > _MAGNITUDE_CAP and abs(base) > 1:
        return None
    return float(base**exponent)


def _literal_fold(args: tuple[Basic, ...], start: float, combine: Callable[[float, float], float]) -> float | None:
    total = start
    for arg in args:
        part = _literal_value(arg)
        if part is None:
            return None
        total = combine(total, part)
    return total


def _floor_div(
    tokens: list[tuple[int, str]],
    local_dict: dict[str, object],
    global_dict: dict[str, object],
) -> list[tuple[int, str]]:
    del local_dict, global_dict
    while True:
        index = next((i for i, token in enumerate(tokens) if token == (OP, "//")), None)
        if index is None:
            return tokens
        left = _mul_start(tokens, index - 1)
        right = _tight_end(tokens, index + 1)
        wrapped = [
            (NAME, "_FloorDiv"),
            (OP, "("),
            (OP, "("),
            *tokens[left:index],
            (OP, ")"),
            (OP, ","),
            (OP, "("),
            *tokens[index + 1 : right],
            (OP, ")"),
            (OP, ")"),
        ]
        tokens = [*tokens[:left], *wrapped, *tokens[right:]]


def _mul_start(tokens: list[tuple[int, str]], last: int) -> int:
    start = _atom_start(tokens, last)
    while start > 0 and tokens[start - 1][1] in {"*", "/", "//", "%", "**", "^"}:
        start = _atom_start(tokens, start - 2)
    return start


def _tight_end(tokens: list[tuple[int, str]], first: int) -> int:
    index = first
    while index < len(tokens) and tokens[index][1] in "+-" and not _ends_operand(tokens, index - 1):
        index += 1
    end = _atom_end(tokens, index)
    if end < len(tokens) and tokens[end][1] in {"**", "^"}:
        return _tight_end(tokens, end + 1)
    return end


def _atom_start(tokens: list[tuple[int, str]], last: int) -> int:
    if tokens[last][1] == "!":
        return _atom_start(tokens, last - 1)
    if tokens[last][1] in ")]}":
        start = _match_open(tokens, last)
        if start > 0 and tokens[start][1] == "(" and tokens[start - 1][0] == NAME:
            start -= 1
    else:
        start = last
    while start > 0 and tokens[start - 1][1] in "+-" and not _ends_operand(tokens, start - 2):
        start -= 1
    return start


def _atom_end(tokens: list[tuple[int, str]], first: int) -> int:
    token = tokens[first]
    if token[0] == NAME and first + 1 < len(tokens) and tokens[first + 1][1] == "(":
        end = _match_close(tokens, first + 1) + 1
    elif token[1] in "([{":
        end = _match_close(tokens, first) + 1
    else:
        end = first + 1
    while end < len(tokens) and tokens[end][1] == "!":
        end += 1
    return end


def _match_open(tokens: list[tuple[int, str]], close: int) -> int:
    want = {")": "(", "]": "[", "}": "{"}[tokens[close][1]]
    depth = 0
    for index in range(close, -1, -1):
        if tokens[index][1] == tokens[close][1]:
            depth += 1
        elif tokens[index][1] == want:
            depth -= 1
            if depth == 0:
                return index
    return 0


def _match_close(tokens: list[tuple[int, str]], open_at: int) -> int:
    want = {"(": ")", "[": "]", "{": "}"}[tokens[open_at][1]]
    depth = 0
    for index in range(open_at, len(tokens)):
        if tokens[index][1] == tokens[open_at][1]:
            depth += 1
        elif tokens[index][1] == want:
            depth -= 1
            if depth == 0:
                return index
    return len(tokens) - 1


def _ends_operand(tokens: list[tuple[int, str]], index: int) -> bool:
    if index < 0:
        return False
    token = tokens[index]
    return token[0] in {NAME, NUMBER} or token[1] in {")", "]", "}", "!"}


_TRANSFORMS = (
    _shield,
    convert_xor,
    *standard_transformations,
    _bare_called,
    implicit_multiplication,
    _floor_div,
)


def _called(rhs: str, name: str) -> bool:
    needle = f"{name}("
    start = 0
    while True:
        at = rhs.find(needle, start)
        if at < 0:
            return False
        if at == 0 or not (rhs[at - 1].isalnum() or rhs[at - 1] == "_"):
            return True
        start = at + 1


class _Tok(NamedTuple):
    kind: str
    text: str
    gap: bool


class _Walk(NamedTuple):
    index: int
    count: int
    depth: int
    expect: bool
    saw: bool
    fault: str | None


def _read_rhs(text: str, start: int) -> tuple[str | None, str | None]:
    tokens = _lex(text, start)
    count, fault = _span(tokens)
    if fault:
        return None, fault
    if count == 0:
        return None, None
    return "".join(tok.text for tok in tokens[:count]), None


def _lex(text: str, start: int) -> list[_Tok]:
    index = start
    limit = len(text)
    gap = False
    tokens: list[_Tok] = []
    while index < limit and text[index] != "\n":
        if text[index] in " \t":
            gap = True
            index += 1
            continue
        number = _UNUM.match(text, index)
        if number:
            tokens.append(_Tok("num", number.group(0), gap))
            index = number.end()
        elif text[index].isalpha() or text[index] == "_":
            name = _IDENT.match(text, index)
            tokens.append(_Tok("name", name.group(0) if name else text[index], gap))
            index = name.end() if name else index + 1
        elif text.startswith(("//", "**"), index):
            tokens.append(_Tok("op", text[index : index + 2], gap))
            index += 2
        elif text[index] in "+-*/%^":
            tokens.append(_Tok("op", text[index], gap))
            index += 1
        elif text[index] == "(":
            tokens.append(_Tok("lparen", "(", gap))
            index += 1
        elif text[index] == ")":
            tokens.append(_Tok("rparen", ")", gap))
            index += 1
        else:
            tokens.append(_Tok("punct", text[index], gap))
            index += 1
        gap = False
    return tokens


def _span(tokens: list[_Tok]) -> tuple[int, str | None]:
    state = _Walk(0, 0, 0, True, False, None)
    while state.index < len(tokens) and state.fault is None:
        nxt = _step(tokens, state)
        if nxt == state:
            break
        state = nxt
    return _closed(state)


def _step(tokens: list[_Tok], state: _Walk) -> _Walk:
    if state.expect:
        return _take_operand(tokens, state)
    return _take_tail(tokens, state)


def _take_operand(tokens: list[_Tok], state: _Walk) -> _Walk:
    kind = _open(tokens, state.index)
    if kind == "bad":
        return state._replace(fault="malformed")
    if kind == "stop":
        return state._replace(fault="malformed") if state.saw else state
    if kind == "paren":
        return state._replace(index=state.index + 1, depth=state.depth + 1, saw=True)
    if kind == "sign":
        return state._replace(index=state.index + 1, saw=True)
    return state._replace(index=state.index + 1, count=state.index + 1, expect=False, saw=True)


def _take_tail(tokens: list[_Tok], state: _Walk) -> _Walk:
    kind = _after_value(tokens, state.index, state.depth)
    if kind in {"dot", "empty"}:
        return state._replace(fault="malformed")
    if kind == "op":
        return state._replace(index=state.index + 1, expect=True)
    if kind == "sep":
        return state._replace(index=state.index + 1, expect=True)
    if kind == "call":
        return state._replace(index=state.index + 1, depth=state.depth + 1, expect=True)
    if kind == "close":
        nxt = state.index + 1
        return state._replace(index=nxt, count=nxt, depth=state.depth - 1)
    return state


def _closed(state: _Walk) -> tuple[int, str | None]:
    if state.fault is not None:
        return 0, state.fault
    if state.expect and state.saw:
        return 0, "malformed"
    if state.expect:
        return 0, None
    if state.depth != 0:
        return 0, "malformed"
    return state.count, None


def _open(tokens: list[_Tok], index: int) -> str:
    token = tokens[index]
    if token.kind == "op" and token.text in "+-":
        return "sign"
    if token.kind == "lparen":
        nxt = tokens[index + 1] if index + 1 < len(tokens) else None
        return "bad" if nxt is not None and nxt.kind == "rparen" else "paren"
    if token.kind in {"num", "name"}:
        return "value"
    return "stop"


def _after_value(tokens: list[_Tok], index: int, depth: int) -> str:
    token = tokens[index]
    if token.kind == "num" and token.text.startswith(".") and not token.gap:
        return "dot"
    if token.kind == "op":
        return "op"
    if token.kind == "punct" and token.text == "," and depth > 0:
        return "sep"
    if token.kind == "lparen" and not token.gap:
        nxt = tokens[index + 1] if index + 1 < len(tokens) else None
        return "empty" if nxt is not None and nxt.kind == "rparen" else "call"
    if token.kind == "rparen" and depth > 0:
        return "close"
    return "end"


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
