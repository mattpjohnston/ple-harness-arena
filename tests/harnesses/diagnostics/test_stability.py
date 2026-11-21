from ple_arena.harnesses.diagnostics.ple_diag.stability import check_stability_data


def test_diverging_residual_series_fails() -> None:
    report = check_stability_data({"residuals": [1, 2, 4, 8]})
    assert report.ok is False
    assert report.findings[0].name == "residual_trend"
    assert report.findings[0].ok is False


def test_converging_series_inside_the_cfl_bound_passes() -> None:
    # abs(speed) * dt / dx = 0.05, under the limit of 1.
    report = check_stability_data(
        {"residuals": [1, 0.5, 0.25, 0.125], "dt": 0.01, "dx": 0.2, "speed": 1, "cfl_limit": 1}
    )
    assert report.ok is True
    assert [item.name for item in report.findings] == ["residual_trend", "cfl"]


def test_time_step_above_the_cfl_bound_fails() -> None:
    # abs(speed) * dt / dx = 4, above the limit of 1. The residual itself falls.
    report = check_stability_data({"residuals": [1, 0.5, 0.25], "dt": 0.2, "dx": 0.1, "speed": 2, "cfl_limit": 1})
    assert report.ok is False
    cfl = next(item for item in report.findings if item.name == "cfl")
    assert cfl.ok is False
    trend = next(item for item in report.findings if item.name == "residual_trend")
    assert trend.ok is True
