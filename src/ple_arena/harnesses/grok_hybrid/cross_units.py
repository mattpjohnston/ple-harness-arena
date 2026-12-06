"""Symbolic evaluation with tracked units.

Expressions are parsed in a closed namespace. Unknown names, attribute access
and Python literals other than numbers are rejected before SymPy sees them.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

import sympy
from sympy import Add, Float, Integer, Mul, Pow, Rational, Symbol
from sympy.parsing.sympy_parser import auto_number, parse_expr
from sympy.physics import units as u
from sympy.physics.units.systems.si import SI
from sympy.physics.units.util import check_dimensions, convert_to, quantity_simplify

_ALLOWED = re.compile(r"[0-9A-Za-z_+\-*/().,\s^]+")
_BAD_DOT = re.compile(r"(?<![0-9])\.|\.(?![0-9])")
_FORBIDDEN_WORD = re.compile(r"\b(?:lambda|eval|exec|import|open|globals|locals|getattr|setattr)\b")
_BINDING_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,40}\Z")

_GLOBALS: dict[str, object] = {
    "__builtins__": {},
    "Integer": Integer,
    "Float": Float,
    "Rational": Rational,
    "Symbol": Symbol,
    "Add": Add,
    "Mul": Mul,
    "Pow": Pow,
}

UNIT_NAMES: dict[str, object] = {
    "N": u.newton,
    "kN": u.kilo * u.newton,
    "MN": u.mega * u.newton,
    "m": u.meter,
    "mm": u.milli * u.meter,
    "cm": u.centi * u.meter,
    "km": u.kilo * u.meter,
    "s": u.second,
    "kg": u.kilogram,
    "Pa": u.pascal,
    "kPa": u.kilo * u.pascal,
    "MPa": u.mega * u.pascal,
    "GPa": u.giga * u.pascal,
}


class UnitMismatchError(ValueError):
    """The two sides do not share a dimension, so neither number may be kept."""


def normalise_units(text: str) -> str:
    cleaned = text.replace("\u00b7", "*").replace("\u22c5", "*").replace("\u2212", "-")
    return " ".join(cleaned.split())


def same_dimension(left: str, right: str) -> bool:
    return _dimension(left) == _dimension(right)


def magnitude_in(expression: str, bindings: tuple[tuple[str, str], ...], units: str) -> float:
    """Evaluate `expression` and return its magnitude in `units`."""
    names: dict[str, object] = dict(UNIT_NAMES)
    for binding_name, binding_expr in bindings:
        if binding_name in UNIT_NAMES or not _BINDING_NAME.fullmatch(binding_name):
            msg = f"binding name {binding_name} is not allowed"
            raise ValueError(msg)
        names[binding_name] = _parse(binding_expr, names)
    expr = _parse(expression, names)
    unit_expr = _parse(units, UNIT_NAMES)
    _require_consistent(expr)
    _require_consistent(unit_expr)
    if expr.is_zero is True:
        return 0.0
    if _dim(expr) != _dim(unit_expr):
        msg = "expression dimension does not match the requested units"
        raise UnitMismatchError(msg)
    return _ratio(expr, unit_expr)


def convert_magnitude(value: float, from_units: str, to_units: str) -> float:
    if not math.isfinite(value):
        msg = "numerical value is not finite"
        raise ValueError(msg)
    written = format(value, ".16g")
    return magnitude_in(f"({written})*({from_units})", (), to_units)


def _dimension(text: str) -> Any:
    expr = _parse(text, UNIT_NAMES)
    _require_consistent(expr)
    return _dim(expr)


def _parse(text: str, names: Mapping[str, object]) -> Any:
    cleaned = _screen(text)
    try:
        return parse_expr(
            cleaned,
            local_dict=dict(names),
            global_dict=dict(_GLOBALS),
            transformations=(auto_number,),
            evaluate=True,
        )
    except Exception as exc:
        msg = "expression could not be evaluated"
        raise ValueError(msg) from exc


def _screen(text: str) -> str:
    cleaned = text.replace("\u00b7", "*").replace("\u22c5", "*").replace("\u2212", "-").strip()
    if not cleaned or len(cleaned) > 2000:
        msg = "expression is empty or too long"
        raise ValueError(msg)
    if _FORBIDDEN_WORD.search(cleaned) or not _ALLOWED.fullmatch(cleaned) or _BAD_DOT.search(cleaned):
        msg = "expression contains unsupported syntax"
        raise ValueError(msg)
    if "__" in cleaned:
        msg = "expression contains unsupported syntax"
        raise ValueError(msg)
    return cleaned.replace("^", "**")


def _require_consistent(expr: Any) -> None:
    try:
        check_dimensions(expr)
    except ValueError as exc:
        msg = "expression adds quantities whose units do not match"
        raise UnitMismatchError(msg) from exc


def _dim(expr: Any) -> Any:
    dimensional = SI.get_dimensional_expr(expr)
    return SI.get_dimension_system().get_dimensional_dependencies(dimensional)


def _ratio(expr: Any, unit_expr: Any) -> float:
    try:
        converted = convert_to(expr, unit_expr)
        ratio = quantity_simplify(converted / unit_expr)
    except Exception as exc:
        msg = "expression could not be converted into the requested units"
        raise ValueError(msg) from exc
    if getattr(ratio, "free_symbols", None):
        msg = "expression did not resolve to a number"
        raise ValueError(msg)
    value = complex(sympy.N(ratio))
    if abs(value.imag) > 1e-9 or not math.isfinite(value.real):
        msg = "expression did not resolve to a finite number"
        raise ValueError(msg)
    return float(value.real)
