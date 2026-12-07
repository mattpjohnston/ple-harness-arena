"""Summary of the settlement file. The grader recomputes the stats from the csv."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close

THRESHOLD_MM = 12.0


def grade(workdir: Path) -> GradeResult:
    try:
        series = _series(workdir / "readings.csv")
    except ValueError:
        return make_result(0.0, hard_constraints_met=False)
    data = read_json(workdir / "summary.json")
    if series is None or data is None:
        return make_result(0.0, hard_constraints_met=False)
    reported_n = number(data, "n")
    reported_mean = number(data, "mean")
    reported_above = number(data, "n_above")
    if reported_n is None or reported_mean is None or reported_above is None:
        return make_result(0.0, hard_constraints_met=False)
    count, mean, above = series
    checks = (
        abs(reported_n - count) < 0.5,
        rel_close(reported_mean, mean, 1e-6),
        abs(reported_above - above) < 0.5,
    )
    matched = sum(1 for item in checks if item)
    scores = {3: 1.0, 2: 0.66, 1: 0.33, 0: 0.1}
    return make_result(scores[matched], hard_constraints_met=matched == 3)


def _series(path: Path) -> tuple[float, float, float] | None:
    if not path.is_file():
        return None
    values: list[float] = []
    for line in path.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.strip():
            continue
        values.append(float(line.split(",")[1]))
    if not values:
        return None
    above = sum(1 for value in values if value > THRESHOLD_MM)
    return float(len(values)), sum(values) / len(values), float(above)
