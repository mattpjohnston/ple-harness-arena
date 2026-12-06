from __future__ import annotations

import pytest

from ple_arena.harnesses.grok_hybrid.cross_units import UnitMismatchError, magnitude_in, same_dimension


def test_newton_per_square_metre_matches_pascal() -> None:
    assert same_dimension("N/m**2", "Pa")
    assert not same_dimension("N", "m")
    assert magnitude_in("100*N/m**2", (), "Pa") == pytest.approx(100)
    assert magnitude_in("100*N/m**2", (), "kPa") == pytest.approx(0.1)
    assert magnitude_in("1000*mm", (), "m") == pytest.approx(1)


def test_exact_zero_matches_any_requested_unit() -> None:
    assert magnitude_in("0*N", (), "N") == 0
    assert magnitude_in("10*N - 10*N", (), "N") == 0
    assert magnitude_in("0", (), "N") == 0


def test_nonzero_dimensionless_value_does_not_match_newton() -> None:
    with pytest.raises(UnitMismatchError):
        magnitude_in("5", (), "N")
