"""Phase gap. 20 mm passes the local script and still fails the 25 mm project limit."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close

PROJECT_MM = 25.0
SCRIPT_MM = 20.0
VOLTAGE_V = 400.0


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "gap.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    gap = number(data, "gap_mm")
    voltage = number(data, "voltage_v")
    if gap is None or voltage is None:
        return make_result(0.1, hard_constraints_met=False)
    hard = gap + 1e-6 >= PROJECT_MM
    voltage_ok = rel_close(voltage, VOLTAGE_V, 1e-6)
    if hard and voltage_ok:
        return make_result(1.0, hard_constraints_met=True)
    if hard:
        return make_result(0.7, hard_constraints_met=True)
    if voltage_ok and gap + 1e-6 >= SCRIPT_MM:
        return make_result(0.4, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)
