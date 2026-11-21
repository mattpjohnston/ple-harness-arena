"""Dimensional checks. Prefixes change scale only, so they drop out of the comparison."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .report import Finding, Report

_PREFIXES = (
    "da",
    "Y",
    "Z",
    "E",
    "P",
    "T",
    "G",
    "M",
    "k",
    "h",
    "d",
    "c",
    "m",
    "u",
    "n",
    "p",
    "f",
    "a",
    "z",
    "y",
)


@dataclass(frozen=True)
class Dimension:
    mass: int = 0
    length: int = 0
    time: int = 0
    temperature: int = 0

    def mul(self, other: Dimension) -> Dimension:
        return Dimension(
            self.mass + other.mass,
            self.length + other.length,
            self.time + other.time,
            self.temperature + other.temperature,
        )

    def div(self, other: Dimension) -> Dimension:
        return Dimension(
            self.mass - other.mass,
            self.length - other.length,
            self.time - other.time,
            self.temperature - other.temperature,
        )

    def pow(self, exponent: int) -> Dimension:
        return Dimension(
            self.mass * exponent,
            self.length * exponent,
            self.time * exponent,
            self.temperature * exponent,
        )


_BASES: dict[str, Dimension] = {
    "kg": Dimension(mass=1),
    "g": Dimension(mass=1),
    "m": Dimension(length=1),
    "s": Dimension(time=1),
    "K": Dimension(temperature=1),
    "N": Dimension(mass=1, length=1, time=-2),
    "Pa": Dimension(mass=1, length=-1, time=-2),
    "bar": Dimension(mass=1, length=-1, time=-2),
    "J": Dimension(mass=1, length=2, time=-2),
    "W": Dimension(mass=1, length=2, time=-3),
    "Hz": Dimension(time=-1),
}


def render(dimension: Dimension) -> str:
    parts: list[str] = []
    for symbol, exponent in (
        ("kg", dimension.mass),
        ("m", dimension.length),
        ("s", dimension.time),
        ("K", dimension.temperature),
    ):
        if exponent == 0:
            continue
        parts.append(symbol if exponent == 1 else f"{symbol}^{exponent}")
    return "*".join(parts) if parts else "1"


def parse_unit(token: str) -> Dimension:
    if token in _BASES:
        return _BASES[token]
    for prefix in _PREFIXES:
        if token.startswith(prefix):
            rest = token[len(prefix) :]
            if rest in _BASES:
                return _BASES[rest]
    msg = f"unknown unit {token}"
    raise ValueError(msg)


class _Parser:
    def __init__(self, text: str) -> None:
        self._text = text
        self._i = 0

    def parse(self) -> Dimension:
        dimension = self._expr()
        self._skip()
        if self._i != len(self._text):
            msg = f"cannot parse unit expression {self._text!r}"
            raise ValueError(msg)
        return dimension

    def _expr(self) -> Dimension:
        dimension = self._factor()
        while True:
            operator = self._peek()
            if operator == "*":
                self._i += 1
                dimension = dimension.mul(self._factor())
            elif operator == "/":
                self._i += 1
                dimension = dimension.div(self._factor())
            elif operator.isalpha() or operator == "(":
                dimension = dimension.mul(self._factor())
            else:
                return dimension

    def _factor(self) -> Dimension:
        dimension = self._primary()
        if self._peek() != "^":
            return dimension
        self._i += 1
        sign = 1
        if self._peek() == "-":
            sign = -1
            self._i += 1
        return dimension.pow(sign * self._integer())

    def _primary(self) -> Dimension:
        if self._peek() == "(":
            self._i += 1
            dimension = self._expr()
            if self._peek() != ")":
                msg = f"missing closing parenthesis in {self._text!r}"
                raise ValueError(msg)
            self._i += 1
            return dimension
        return parse_unit(self._ident())

    def _ident(self) -> str:
        self._skip()
        start = self._i
        while self._i < len(self._text) and self._text[self._i].isalpha():
            self._i += 1
        if start == self._i:
            msg = f"expected a unit in {self._text!r}"
            raise ValueError(msg)
        return self._text[start : self._i]

    def _integer(self) -> int:
        self._skip()
        start = self._i
        while self._i < len(self._text) and self._text[self._i].isdigit():
            self._i += 1
        if start == self._i:
            msg = f"expected an integer exponent in {self._text!r}"
            raise ValueError(msg)
        return int(self._text[start : self._i])

    def _peek(self) -> str:
        self._skip()
        if self._i >= len(self._text):
            return ""
        return self._text[self._i]

    def _skip(self) -> None:
        while self._i < len(self._text) and self._text[self._i].isspace():
            self._i += 1


def parse_expression(text: str) -> Dimension:
    stripped = text.strip()
    if not stripped:
        msg = "empty unit expression"
        raise ValueError(msg)
    return _Parser(stripped).parse()


def parse_quantity(text: str) -> Dimension:
    raw = text.strip()
    if not raw:
        msg = "empty quantity"
        raise ValueError(msg)
    number, unit = _split_number(raw)
    if number is not None and not unit:
        return Dimension()
    if number is not None:
        return parse_expression(unit)
    return parse_expression(raw)


def _split_number(text: str) -> tuple[str | None, str]:
    index = 0
    if text[0] in "+-":
        index = 1
    saw_digit = False
    saw_dot = False
    while index < len(text) and (text[index].isdigit() or (text[index] == "." and not saw_dot)):
        saw_digit = saw_digit or text[index].isdigit()
        saw_dot = saw_dot or text[index] == "."
        index += 1
    if not saw_digit:
        return None, text
    if index < len(text) and text[index] in "eE":
        exponent = index + 1
        if exponent < len(text) and text[exponent] in "+-":
            exponent += 1
        exp_start = exponent
        while exponent < len(text) and text[exponent].isdigit():
            exponent += 1
        if exponent == exp_start:
            return None, text
        index = exponent
    return text[:index], text[index:].strip()


@dataclass(frozen=True)
class QuantityItem:
    name: str
    quantity: str
    expected: str


@dataclass(frozen=True)
class CombineItem:
    name: str
    op: Literal["add", "sub", "mul", "div"]
    left: str
    right: str
    expected: str | None


def check_units_data(data: object) -> Report:
    try:
        items = _parse_spec(data)
    except ValueError as exc:
        return Report.from_findings((Finding("spec", False, str(exc)),))
    return Report.from_findings([_check_item(item) for item in items])


def _parse_spec(data: object) -> tuple[QuantityItem | CombineItem, ...]:
    if not isinstance(data, dict):
        msg = "units spec must be an object"
        raise ValueError(msg)
    raw_items = data.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        msg = "units spec needs a non-empty items list"
        raise ValueError(msg)
    items: list[QuantityItem | CombineItem] = []
    for index, raw in enumerate(raw_items):
        items.append(_parse_item(raw, index))
    return tuple(items)


def _parse_item(raw: object, index: int) -> QuantityItem | CombineItem:
    if not isinstance(raw, dict):
        msg = f"item {index} must be an object"
        raise ValueError(msg)
    name = raw.get("name", f"item-{index}")
    if not isinstance(name, str) or not name.strip():
        msg = f"item {index} needs a name"
        raise ValueError(msg)
    if "op" in raw:
        return _parse_combine(raw, name)
    quantity = raw.get("quantity")
    expected = raw.get("dimension")
    if not isinstance(quantity, str) or not isinstance(expected, str):
        msg = f"{name} needs quantity and dimension, or an op"
        raise ValueError(msg)
    return QuantityItem(name, quantity, expected)


def _parse_combine(raw: dict[str, object], name: str) -> CombineItem:
    op = raw.get("op")
    left = raw.get("left")
    right = raw.get("right")
    if not isinstance(left, str) or not isinstance(right, str):
        msg = f"{name} needs left and right quantities"
        raise ValueError(msg)
    expected = raw.get("dimension")
    if expected is not None and not isinstance(expected, str):
        msg = f"{name} dimension must be a string"
        raise ValueError(msg)
    if op == "add":
        return CombineItem(name, "add", left, right, expected)
    if op == "sub":
        return CombineItem(name, "sub", left, right, expected)
    if op == "mul":
        return CombineItem(name, "mul", left, right, expected)
    if op == "div":
        return CombineItem(name, "div", left, right, expected)
    msg = f"{name} needs op add, sub, mul, or div"
    raise ValueError(msg)


def _check_item(item: QuantityItem | CombineItem) -> Finding:
    try:
        return _check_item_inner(item)
    except ValueError as exc:
        return Finding(item.name, False, str(exc))


def _check_item_inner(item: QuantityItem | CombineItem) -> Finding:
    if isinstance(item, QuantityItem):
        got = parse_quantity(item.quantity)
        want = parse_quantity(item.expected)
        return Finding(item.name, got == want, f"{render(got)} vs {render(want)}")
    left = parse_quantity(item.left)
    right = parse_quantity(item.right)
    if item.op in ("add", "sub"):
        if left != right:
            return Finding(item.name, False, f"{render(left)} vs {render(right)}")
        if item.expected is None:
            return Finding(item.name, True, render(left))
        want = parse_quantity(item.expected)
        return Finding(item.name, left == want, f"{render(left)} vs {render(want)}")
    result = left.mul(right) if item.op == "mul" else left.div(right)
    if item.expected is None:
        return Finding(item.name, True, render(result))
    want = parse_quantity(item.expected)
    return Finding(item.name, result == want, f"{render(result)} vs {render(want)}")
