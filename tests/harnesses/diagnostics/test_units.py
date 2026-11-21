from ple_arena.harnesses.diagnostics.ple_diag.units import check_units_data


def test_megapascal_matches_newton_per_square_metre() -> None:
    report = check_units_data({"items": [{"name": "pressure", "quantity": "250 MPa", "dimension": "N/m^2"}]})
    assert report.ok is True
    assert report.findings[0].detail == "kg*m^-1*s^-2 vs kg*m^-1*s^-2"


def test_pascal_from_base_units() -> None:
    report = check_units_data({"items": [{"name": "pascal_from_base", "quantity": "1 kg/(m*s^2)", "dimension": "Pa"}]})
    assert report.ok is True


def test_adding_metres_to_seconds_fails() -> None:
    report = check_units_data({"items": [{"name": "length_plus_time", "op": "add", "left": "2 m", "right": "3 s"}]})
    assert report.ok is False
    assert report.findings[0].ok is False
    assert report.findings[0].name == "length_plus_time"
    assert "m" in report.findings[0].detail
    assert "s" in report.findings[0].detail


def test_adding_lengths_passes() -> None:
    report = check_units_data({"items": [{"name": "span", "op": "add", "left": "2 m", "right": "50 cm"}]})
    assert report.ok is True


def test_force_over_area_matches_pascal() -> None:
    report = check_units_data(
        {
            "items": [
                {"name": "pressure", "op": "div", "left": "8 N", "right": "2 m^2", "dimension": "Pa"},
            ]
        }
    )
    assert report.ok is True


def test_force_over_length_is_not_pressure() -> None:
    report = check_units_data(
        {
            "items": [
                {"name": "line_load", "op": "div", "left": "8 N", "right": "2 m", "dimension": "Pa"},
            ]
        }
    )
    assert report.ok is False
