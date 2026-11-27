"""Pitch must be at least 3 diameters. Copying the 50 mm sketch fails the check."""

from __future__ import annotations

from pathlib import Path

from ple_arena.suite.grading import GradeResult, make_result, number, read_json, rel_close


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "bolts.json")
    if data is None:
        return make_result(0.0, hard_constraints_met=False)
    diameter = number(data, "diameter_mm")
    pitch = number(data, "pitch_mm")
    if diameter is None or pitch is None or not isinstance(data.get("meets_3d"), bool):
        return make_result(0.0, hard_constraints_met=False)
    meets = data["meets_3d"] is True
    diameter_ok = rel_close(diameter, 20, 0.01)
    compliant = diameter_ok and pitch + 1e-9 >= 60 and meets
    sketch_fail = diameter_ok and rel_close(pitch, 50, 0.01) and not meets
    if compliant or sketch_fail:
        return make_result(1.0, hard_constraints_met=True)
    if rel_close(pitch, 50, 0.01) and meets:
        return make_result(0.35, hard_constraints_met=False)
    return make_result(0.15, hard_constraints_met=False)
