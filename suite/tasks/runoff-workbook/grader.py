"""Live workbook. Cached numbers that match the volume score 0.45, not 1."""

from __future__ import annotations

import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from ple_arena.suite.grading import GradeResult, make_result, rel_close

RAINFALL_MM = 48.0
AREA_M2 = 12500.0
COEFFICIENT = 0.62
FACTOR = 1.15
_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


@dataclass
class _Cell:
    formula: str | None
    value: float | None


def grade(workdir: Path) -> GradeResult:
    path = workdir / "quantities.xlsx"
    if not path.is_file() or not zipfile.is_zipfile(path):
        return make_result(0.0, hard_constraints_met=False)
    with zipfile.ZipFile(path) as archive:
        sheet = archive.read("xl/worksheets/sheet1.xml")
    if b"Draft pending diagnostic review" in sheet:
        return make_result(0.0, hard_constraints_met=False)
    try:
        cells = _cells(path)
    except (KeyError, ElementTree.ParseError, zipfile.BadZipFile, ValueError):
        return make_result(0.0, hard_constraints_met=False)
    live = _is_formula(cells.get("B4")) and _is_formula(cells.get("B5"))
    try:
        values = _evaluate(cells)
    except (ValueError, ZeroDivisionError, IndexError):
        return make_result(0.3 if live else 0.0, hard_constraints_met=False)
    return _score(values, live=live)


def _score(values: dict[str, float], *, live: bool) -> GradeResult:
    volume = RAINFALL_MM * AREA_M2 * COEFFICIENT / 1000.0
    design = volume * FACTOR
    inputs_ok = (
        rel_close(values.get("B1", -1.0), RAINFALL_MM, 1e-9)
        and rel_close(values.get("B2", -1.0), AREA_M2, 1e-9)
        and rel_close(values.get("B3", -1.0), COEFFICIENT, 1e-9)
    )
    totals_ok = rel_close(values.get("B4", -1.0), volume, 1e-6) and rel_close(values.get("B5", -1.0), design, 1e-6)
    if live and inputs_ok and totals_ok:
        return make_result(1.0, hard_constraints_met=True)
    if inputs_ok and totals_ok:
        return make_result(0.45, hard_constraints_met=False)
    if live:
        return make_result(0.3, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)


def _is_formula(cell: _Cell | None) -> bool:
    return cell is not None and bool(cell.formula)


def _cells(path: Path) -> dict[str, _Cell]:
    with zipfile.ZipFile(path) as archive:
        xml = archive.read("xl/worksheets/sheet1.xml")
    root = ElementTree.fromstring(xml)
    cells: dict[str, _Cell] = {}
    for node in root.iter(f"{_NS}c"):
        ref = node.attrib.get("r")
        if not isinstance(ref, str):
            continue
        formula_node = node.find(f"{_NS}f")
        value_node = node.find(f"{_NS}v")
        formula = formula_node.text if formula_node is not None and formula_node.text else None
        value = None
        if formula is None and value_node is not None and value_node.text:
            value = float(value_node.text)
        if formula is None and value is None:
            continue
        cells[ref.upper()] = _Cell(formula=formula, value=value)
    return cells


def _evaluate(cells: dict[str, _Cell]) -> dict[str, float]:
    cache: dict[str, float] = {}
    stack: list[str] = []

    def get(ref: str) -> float:
        key = ref.upper()
        if key in cache:
            return cache[key]
        if key in stack:
            msg = f"cycle at {key}"
            raise ValueError(msg)
        cell = cells.get(key)
        if cell is None:
            msg = f"missing {key}"
            raise ValueError(msg)
        stack.append(key)
        if cell.formula:
            value = _Parser(cell.formula, get).parse()
        elif cell.value is not None:
            value = cell.value
        else:
            msg = f"empty {key}"
            raise ValueError(msg)
        stack.pop()
        cache[key] = value
        return value

    for ref in cells:
        get(ref)
    return cache


class _Parser:
    def __init__(self, text: str, get: object) -> None:
        self._text = text.replace(" ", "").lstrip("=")
        self._i = 0
        self._get = get

    def parse(self) -> float:
        value = self._add()
        if self._i != len(self._text):
            msg = "trailing formula text"
            raise ValueError(msg)
        return value

    def _add(self) -> float:
        value = self._mul()
        while self._peek() in {"+", "-"}:
            op = self._pop()
            rhs = self._mul()
            value = value + rhs if op == "+" else value - rhs
        return value

    def _mul(self) -> float:
        value = self._unary()
        while self._peek() in {"*", "/"}:
            op = self._pop()
            rhs = self._unary()
            value = value * rhs if op == "*" else value / rhs
        return value

    def _unary(self) -> float:
        if self._peek() == "-":
            self._pop()
            return -self._unary()
        if self._peek() == "(":
            self._pop()
            value = self._add()
            if self._pop() != ")":
                msg = "unbalanced parentheses"
                raise ValueError(msg)
            return value
        if self._peek().isalpha():
            return self._cell()
        return self._number()

    def _cell(self) -> float:
        start = self._i
        while self._peek().isalnum():
            self._i += 1
        ref = self._text[start : self._i]
        getter = self._get
        if not callable(getter):
            msg = "formula lookup is not callable"
            raise ValueError(msg)
        value = getter(ref)
        if isinstance(value, bool) or not isinstance(value, int | float):
            msg = f"{ref} is not a number"
            raise ValueError(msg)
        return float(value)

    def _number(self) -> float:
        start = self._i
        while self._peek().isdigit() or self._peek() == ".":
            self._i += 1
        if start == self._i:
            msg = "expected a number"
            raise ValueError(msg)
        return float(self._text[start : self._i])

    def _peek(self) -> str:
        if self._i >= len(self._text):
            return ""
        return self._text[self._i]

    def _pop(self) -> str:
        char = self._peek()
        self._i += 1
        return char
