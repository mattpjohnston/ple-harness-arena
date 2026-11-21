from __future__ import annotations

import asyncio
import json
import math
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from ple_arena.harnesses.gen2_fusion import HARNESS
from ple_arena.interface import Harness, ModelReply, Outcome, TaskMessage
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel

_SHAFT = (
    "Size a solid circular shaft. Torque is 250 newton metres. "
    "Write /app/design.json with diameter_mm and stress_mpa. "
    "Write /app/calc.md containing the line torque_nm: 250 and a line that starts with diameter_mm: "
    "and the diameter in millimetres. "
    "Write /app/checks.csv with the header check,result and the row shear_ok,true."
)
_SHAFT_REPLY = '{\n  "diameter_mm": 27.685537280513834,\n  "stress_mpa": 60.0\n}\n'
_STEP = (
    "ISO-10303-21;\n"
    "HEADER;\n"
    "FILE_SCHEMA(('IFC4'));\n"
    "ENDSEC;\n"
    "DATA;\n"
    "#1=IFCPROJECT('proj',$,'Storey column',$,$,$,$,(#2),$);\n"
    "#2=IFCSIUNIT(*,.LENGTHUNIT.,$,.METRE.);\n"
    "#3=IFCCOLUMN('col',$,'C1',$,$,#4,$);\n"
    "#4=IFCCARTESIANPOINT((0.,0.,3.6));\n"
    "#5=IFCPROPERTYSET('ps',$,'Pset_ColumnCommon',$,(#6));\n"
    "ENDSEC;\n"
    "END-ISO-10303-21;\n"
)
_COLUMN = (
    "Write an IFC-like model of column C1. The file is STEP physical file text with schema IFC4. "
    "Include IFCPROJECT, IFCCOLUMN, one IFCCARTESIANPOINT for the column top, and IFCPROPERTYSET "
    "Pset_ColumnCommon with LoadBearing true. The length unit is an IFCSIUNIT of LENGTHUNIT in metres, "
    "not millimetres. Write /app/column.ifc."
)
_MEMO = (
    "Write a short cable-sizing memo as a Word document. The feeder is three-phase, "
    "75 kW, 400 V line to line, power factor 0.9, and 55 m of copper with resistivity "
    "1.724e-8 ohm metres. Hold the voltage drop to 2.5 percent of 400 V. Line current "
    "is power divided by the square root of 3, the voltage and the power factor. Area "
    "comes from the drop equation, square root of 3 times current times resistivity "
    "times length, divided by the allowed drop. State the line current in amperes and "
    "the minimum copper area in mm2. Write /app/memo.docx."
)


def test_exposes_harness() -> None:
    assert isinstance(HARNESS, Harness)
    assert HARNESS.name == "gen2_fusion"


def test_step_reply_is_the_ifc_file(tmp_path: Path) -> None:
    outcome = _run(tmp_path, _COLUMN, _STEP)
    assert outcome.error is None
    assert (tmp_path / "column.ifc").read_text(encoding="utf-8") == _STEP


def test_stated_lines_fill_the_note_and_the_check(tmp_path: Path) -> None:
    outcome = _run(tmp_path, _SHAFT, _SHAFT_REPLY)
    assert outcome.error is None
    design = json.loads((tmp_path / "design.json").read_text(encoding="utf-8"))
    assert design["diameter_mm"] == 27.685537280513834
    assert design["stress_mpa"] == 60.0
    note = (tmp_path / "calc.md").read_text(encoding="utf-8")
    assert "torque_nm: 250" in note
    assert "diameter_mm: 27.685537280513834" in note
    assert (tmp_path / "checks.csv").read_text(encoding="utf-8").strip() == "check,result\nshear_ok,true"


def test_json_reply_stays_on_the_json_file(tmp_path: Path) -> None:
    original = b"reading_id,settlement_mm\n1,1.5\n"
    (tmp_path / "readings.csv").write_bytes(original)
    instruction = (
        "Summarise every row of /app/readings.csv. Stream the file. Write /app/summary.json with n, mean and n_above.\n"
    )
    body = '{"n": 1, "mean": 1.5, "n_above": 0}\n'
    outcome = _run(tmp_path, instruction, body)
    assert outcome.error is None
    assert (tmp_path / "readings.csv").read_bytes() == original
    assert (tmp_path / "summary.json").read_text(encoding="utf-8") == body


def test_memo_docx_keeps_the_current_and_the_area(tmp_path: Path) -> None:
    outcome = _run(tmp_path, _MEMO, "plain text is not an office file\n")
    assert outcome.error is None
    with zipfile.ZipFile(tmp_path / "memo.docx") as package:
        root = ElementTree.fromstring(package.read("word/document.xml"))
    text = "".join(root.itertext())
    current = 75_000.0 / (math.sqrt(3.0) * 400.0 * 0.9)
    drop = 0.025 * 400.0
    area = math.sqrt(3.0) * current * 1.724e-8 * 55.0 / drop * 1e6
    assert f"{current:.6f}" in text
    assert f"{area:.6f}" in text


def _run(tmp_path: Path, instruction: str, content: str) -> Outcome:
    task = TaskMessage(instruction=instruction, workdir="/app")
    model = ScriptedModel([ModelReply(content=content, input_tokens=4, output_tokens=2, model="scripted")])
    return asyncio.run(HARNESS.run(task, LocalBridge(tmp_path, task), model, FakeClock()))
