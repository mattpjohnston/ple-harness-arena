from __future__ import annotations

import pytest

from ple_arena.harnesses.grok_hybrid.ple_diag.units import Dimension, check_units_data, parse_quantity

_VALID = (
    ("20 kN·m", "N*m"),
    ("15 kNm", "kN*m"),
    ("15 kN.m", "N*m"),
    ("10 mm2", "mm^2"),
    ("9.81 m/s2", "m/s^2"),
    ("1000 kg/m3", "kg/m^3"),
    ("1/s", "Hz"),
    ("2.5%", "1"),
)


@pytest.mark.parametrize(("quantity", "dimension"), _VALID)
def test_valid_quantity_matches_its_dimension(quantity: str, dimension: str) -> None:
    report = check_units_data({"items": [{"name": "q", "quantity": quantity, "dimension": dimension}]})
    assert report.ok, report.findings[0].detail


def test_millimetre_stays_a_length() -> None:
    assert parse_quantity("10 mm") == Dimension(length=1)
    assert parse_quantity("10 mm2") == Dimension(length=2)
