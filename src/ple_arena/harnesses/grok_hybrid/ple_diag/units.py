from __future__ import annotations

import re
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


_BASE_NAMES = tuple(sorted(_BASES, key=len, reverse=True))
_UNIT_DOT = re.compile(r"(?<=[A-Za-z])\.(?=[A-Za-z])")


def parse_unit(token: str) -> Dimension:
    if not token:
        msg = "unknown unit"
        raise ValueError(msg)
    dimension = Dimension()
    index = 0
    while index < len(token):
        matched = _match_span(token[index:])
        if matched is None:
            msg = f"unknown unit {token}"
            raise ValueError(msg)
        length, part = matched
        dimension = dimension.mul(part)
        index += length
    return dimension


def _match_span(token: str) -> tuple[int, Dimension] | None:
    best: tuple[int, Dimension] | None = None
    for name in _BASE_NAMES:
        if token.startswith(name):
            best = (len(name), _BASES[name])
            break
    for prefix in _PREFIXES:
        if not token.startswith(prefix):
            continue
        rest = token[len(prefix) :]
        for name in _BASE_NAMES:
            if rest.startswith(name):
                length = len(prefix) + len(name)
                if best is None or length > best[0]:
                    best = (length, _BASES[name])
                break
    return best


class _Parser:
    def __init__(self, text: str) -> None:
        self._text = text
        self._i = 0

    def parse(self) -> Dimension:
        self._skip()
        if self._text[self._i :] == "%":
            return Dimension()
        if self._peek() == "/":
            self._i += 1
            dimension = Dimension().div(self._factor())
        else:
            dimension = self._factor()
        dimension = self._operators(dimension)
        self._skip()
        if self._i != len(self._text):
            msg = f"cannot parse unit expression {self._text!r}"
            raise ValueError(msg)
        return dimension

    def _operators(self, dimension: Dimension) -> Dimension:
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
        if self._peek() == "^":
            self._i += 1
            sign = 1
            if self._peek() == "-":
                sign = -1
                self._i += 1
            return dimension.pow(sign * self._integer())
        if self._peek().isdigit():
            return dimension.pow(self._integer())
        return dimension

    def _primary(self) -> Dimension:
        if self._peek() == "%":
            self._i += 1
            return Dimension()
        if self._peek() == "(":
            self._i += 1
            dimension = self._factor()
            dimension = self._operators(dimension)
            if self._peek() != ")":
                msg = f"missing closing parenthesis in {self._text!r}"
                raise ValueError(msg)
            self._i += 1
            return dimension
        if self._peek().isdigit():
            self._integer()
            if self._peek() == "/":
                self._i += 1
                return Dimension().div(self._factor())
            return Dimension()
        return self._one_unit()

    def _one_unit(self) -> Dimension:
        self._skip()
        matched = _match_span(self._text[self._i :])
        if matched is None:
            msg = f"expected a unit in {self._text!r}"
            raise ValueError(msg)
        length, dimension = matched
        self._i += length
        return dimension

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
    stripped = _normalise_unit_text(text)
    if not stripped:
        msg = "empty unit expression"
        raise ValueError(msg)
    return _Parser(stripped).parse()


def parse_quantity(text: str) -> Dimension:
    raw = _normalise_unit_text(text)
    if not raw:
        msg = "empty quantity"
        raise ValueError(msg)
    if raw == "%":
        return Dimension()
    if raw.endswith("%"):
        body = raw[:-1].strip()
        number, unit = _split_number(body) if body else (None, "")
        if number is not None and not unit:
            return Dimension()
        msg = f"cannot parse unit expression {text!r}"
        raise ValueError(msg)
    number, unit = _split_number(raw)
    if number is not None and not unit:
        return Dimension()
    if number is not None:
        return parse_expression(unit)
    return parse_expression(raw)


def _normalise_unit_text(text: str) -> str:
    cleaned = text.strip().replace("\u00b7", "*").replace("\u22c5", "*")
    return _UNIT_DOT.sub("*", cleaned)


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
