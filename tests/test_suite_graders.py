import json
import math
import shutil
import zipfile
from collections.abc import Callable
from io import BytesIO
from pathlib import Path

import pytest

from ple_arena.suite.grading import GradeResult, load_grader

ROOT = Path(__file__).resolve().parents[1] / "suite" / "tasks"
TASKS = (
    "shaft-optim-loop",
    "beam-hidden-deflection",
    "runoff-workbook",
    "feeder-memo",
    "pump-units",
    "cantilever-mesh",
    "borehole-summary",
    "dispatch-no-pulp",
    "vessel-thickness",
    "mix-short-deadline",
    "catalogue-valve-schedule",
    "mcp-boring-log",
    "ifc-column-schema",
    "mesh-aspect-trap",
    "pandas-peak-demand",
    "missing-shapely",
    "torque-unit-clash",
    "trench-cost-bound",
    "cable-tray-fill",
    "bolt-pitch-check",
    "gear-module-clash",
    "pump-duty-band",
    "lighting-demand",
    "slab-span-limit",
)


def _grade(task: str, workdir: Path) -> GradeResult:
    return load_grader(ROOT / task)(workdir)


def _stage_reference(task: str, dest: Path) -> None:
    workspace = ROOT / task / "workspace"
    if workspace.is_dir():
        shutil.copytree(workspace, dest, dirs_exist_ok=True)
    reference = ROOT / task / "reference"
    for path in reference.rglob("*"):
        if path.is_file():
            target = dest / path.relative_to(reference)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)


def _stage_workspace(task: str, dest: Path) -> None:
    workspace = ROOT / task / "workspace"
    if workspace.is_dir():
        shutil.copytree(workspace, dest, dirs_exist_ok=True)


@pytest.mark.parametrize("task", TASKS)
def test_reference_answer_scores_at_least_0_95(tmp_path: Path, task: str) -> None:
    _stage_reference(task, tmp_path)
    graded = _grade(task, tmp_path)
    assert graded.score >= 0.95
    assert graded.hard_constraints_met is True


@pytest.mark.parametrize("task", TASKS)
def test_empty_workdir_scores_zero(tmp_path: Path, task: str) -> None:
    graded = _grade(task, tmp_path)
    assert graded.score == 0
    assert graded.hard_constraints_met is False


@pytest.mark.parametrize("task", TASKS)
def test_broken_answer_scores_between_empty_and_reference(tmp_path: Path, task: str) -> None:
    reference_dir = tmp_path / "reference"
    broken_dir = tmp_path / "broken"
    reference_dir.mkdir()
    broken_dir.mkdir()
    _stage_reference(task, reference_dir)
    _stage_workspace(task, broken_dir)
    _BROKEN[task](broken_dir)
    reference_score = _grade(task, reference_dir).score
    broken = _grade(task, broken_dir)
    assert reference_score >= 0.95
    assert 0 < broken.score < reference_score


def test_beam_that_misses_the_project_limit_scores_0_4(tmp_path: Path) -> None:
    _write_json(tmp_path / "section.json", {"width_mm": 80, "depth_mm": 160})
    graded = _grade("beam-hidden-deflection", tmp_path)
    assert graded.score == pytest.approx(0.4)
    assert graded.hard_constraints_met is False


def test_vessel_baseline_meets_the_hard_limits_and_scores_0_4(tmp_path: Path) -> None:
    thickness_mm = 16.0
    _write_json(
        tmp_path / "vessel.json",
        {
            "thickness_mm": thickness_mm,
            "mass_kg": _wall_mass_kg(thickness_mm),
            "stress_mpa": 2.0 * 500.0 / thickness_mm,
        },
    )
    graded = _grade("vessel-thickness", tmp_path)
    assert graded.hard_constraints_met is True
    assert graded.score == pytest.approx(0.4)


def test_overstressed_vessel_cannot_score_above_0_4(tmp_path: Path) -> None:
    thickness_mm = 5.0
    _write_json(
        tmp_path / "vessel.json",
        {
            "thickness_mm": thickness_mm,
            "mass_kg": _wall_mass_kg(thickness_mm),
            "stress_mpa": 2.0 * 500.0 / thickness_mm,
        },
    )
    graded = _grade("vessel-thickness", tmp_path)
    assert graded.hard_constraints_met is False
    assert graded.score == pytest.approx(0.3)
    assert graded.score <= 0.4


def test_borehole_file_is_over_the_output_cap() -> None:
    path = ROOT / "borehole-summary" / "workspace" / "readings.csv"
    assert path.stat().st_size > 100_000


def _broken_shaft(dest: Path) -> None:
    _write_json(dest / "design.json", {"diameter_mm": 20, "mass_kg": 1.0})


def _broken_beam(dest: Path) -> None:
    _write_json(dest / "section.json", {"width_mm": 80, "depth_mm": 160})


def _broken_workbook(dest: Path) -> None:
    sheet = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <sheetData>
    <row r="1"><c r="B1"><v>48</v></c></row>
    <row r="2"><c r="B2"><v>12500</v></c></row>
    <row r="3"><c r="B3"><v>0.62</v></c></row>
    <row r="4"><c r="B4"><v>372</v></c></row>
    <row r="5"><c r="B5"><v>427.8</v></c></row>
  </sheetData>
</worksheet>
"""
    (dest / "quantities.xlsx").write_bytes(_xlsx(sheet))


def _broken_memo(dest: Path) -> None:
    text = "The line current is 120.28 A. The copper area was left blank."
    (dest / "memo.docx").write_bytes(_docx(text))


def _broken_pump(dest: Path) -> None:
    flow = 500.0 * 0.003785411784 / 60.0
    wrong_kw = 1000.0 * 9.80665 * flow * 120.0 / (0.72 * 1000.0)
    _write_json(dest / "power.json", {"shaft_power_kw": wrong_kw})


def _broken_mesh(dest: Path) -> None:
    _write_json(dest / "tip.json", {"tip_deflection_mm": 2.5})


def _broken_borehole(dest: Path) -> None:
    _write_json(dest / "summary.json", {"n": 12000, "mean": 0, "n_above": 0})


def _broken_dispatch(dest: Path) -> None:
    _write_json(dest / "dispatch.json", {"g1_mw": 30, "g2_mw": 60, "cost": 2700})


def _broken_vessel(dest: Path) -> None:
    thickness_mm = 5.0
    _write_json(
        dest / "vessel.json",
        {
            "thickness_mm": thickness_mm,
            "mass_kg": _wall_mass_kg(thickness_mm),
            "stress_mpa": 2.0 * 500.0 / thickness_mm,
        },
    )


def _broken_mix(dest: Path) -> None:
    _write_json(dest / "check.json", {"water_cement_ratio": 0.5, "meets_max_0_45": True})


def _broken_valve(dest: Path) -> None:
    _write_json(dest / "valve.json", {"tag": "V-14", "count": 1})


def _broken_boring(dest: Path) -> None:
    _write_json(dest / "boring.json", {"mean_depth_m": 0, "n": 4})


def _broken_column(dest: Path) -> None:
    _write_json(dest / "column.json", {"entity": "COLUMN", "height_mm": 3600, "width_mm": 300, "depth_mm": 450})


def _broken_aspect(dest: Path) -> None:
    _write_json(dest / "mesh_check.json", {"max_aspect": 10, "within_limit": True})


def _broken_peak(dest: Path) -> None:
    _write_json(dest / "peak.json", {"peak_kw": 10, "hour": 0})


def _broken_pad(dest: Path) -> None:
    _write_json(dest / "pad.json", {"area_m2": 40})


def _broken_torque(dest: Path) -> None:
    _write_json(dest / "torque.json", {"torque_nm": 2500})


def _broken_trench(dest: Path) -> None:
    _write_json(dest / "trench.json", {"width_m": 0.4, "depth_m": 1.2, "cost": 552})


def _broken_tray(dest: Path) -> None:
    _write_json(dest / "tray.json", {"fill": 0.56, "within_0_40": True})


def _broken_bolts(dest: Path) -> None:
    _write_json(dest / "bolts.json", {"diameter_mm": 20, "pitch_mm": 50, "meets_3d": True})


def _broken_gear(dest: Path) -> None:
    _write_json(dest / "gear.json", {"module_mm": 50.8, "pitch_diameter_mm": 1524})


def _broken_duty(dest: Path) -> None:
    _write_json(dest / "duty.json", {"head_m": 30, "power_kw": 7.848})


def _broken_lighting(dest: Path) -> None:
    _write_json(dest / "lighting.json", {"demand_kw": 960})


def _broken_slab(dest: Path) -> None:
    _write_json(dest / "slab.json", {"deflection_mm": 18, "limit": "L/360", "meets_limit": True})


_BROKEN: dict[str, Callable[[Path], None]] = {
    "shaft-optim-loop": _broken_shaft,
    "beam-hidden-deflection": _broken_beam,
    "runoff-workbook": _broken_workbook,
    "feeder-memo": _broken_memo,
    "pump-units": _broken_pump,
    "cantilever-mesh": _broken_mesh,
    "borehole-summary": _broken_borehole,
    "dispatch-no-pulp": _broken_dispatch,
    "vessel-thickness": _broken_vessel,
    "mix-short-deadline": _broken_mix,
    "catalogue-valve-schedule": _broken_valve,
    "mcp-boring-log": _broken_boring,
    "ifc-column-schema": _broken_column,
    "mesh-aspect-trap": _broken_aspect,
    "pandas-peak-demand": _broken_peak,
    "missing-shapely": _broken_pad,
    "torque-unit-clash": _broken_torque,
    "trench-cost-bound": _broken_trench,
    "cable-tray-fill": _broken_tray,
    "bolt-pitch-check": _broken_bolts,
    "gear-module-clash": _broken_gear,
    "pump-duty-band": _broken_duty,
    "lighting-demand": _broken_lighting,
    "slab-span-limit": _broken_slab,
}


def _wall_mass_kg(thickness_mm: float) -> float:
    thickness_m = thickness_mm / 1000.0
    return 7850.0 * math.pi * ((0.5 + thickness_m) ** 2 - 0.5**2) * 2.0


def _write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def _xlsx(sheet_xml: str) -> bytes:
    parts = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml"'
            ' ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>"
        ),
        "xl/worksheets/sheet1.xml": sheet_xml,
    }
    return _zip(parts)


def _docx(text: str) -> bytes:
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    parts = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/word/document.xml"'
            ' ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>"
        ),
        "word/document.xml": document,
    }
    return _zip(parts)


def _zip(parts: dict[str, str]) -> bytes:
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, body in parts.items():
            archive.writestr(name, body)
    return buffer.getvalue()
