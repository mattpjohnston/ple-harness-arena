"""A text reply still becomes a docx or a live xlsx when the instruction asks for one."""

from __future__ import annotations

import asyncio
import io
import math
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from ple_arena.harnesses.grok_hybrid import HARNESS
from ple_arena.harnesses.grok_hybrid.office import docx_bytes
from ple_arena.interface import ModelReply, TaskMessage
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"

_MEMO = (
    "Write a short cable-sizing memo as a Word document. The feeder is three-phase, "
    "75 kW, 400 V line to line, power factor 0.9, and 55 m of copper with resistivity "
    "1.724e-8 ohm metres. Hold the voltage drop to 2.5 percent of 400 V. Line current "
    "is power divided by the square root of 3, the voltage and the power factor. Area "
    "comes from the drop equation, square root of 3 times current times resistivity "
    "times length, divided by the allowed drop. State the line current in amperes and "
    "the minimum copper area in mm2. Write /app/memo.docx."
)
_SHEET = (
    "Build a live workbook for one catchment. Rainfall is 48 mm. Area is 12500 square "
    "metres. Runoff coefficient is 0.62. Put rainfall in B1, area in B2 and the "
    "coefficient in B3. B4 is a formula for volume in cubic metres, rainfall times area "
    "times the coefficient, divided by 1000. B5 is a formula for the design volume, the "
    "B4 result times 1.15. Do not type those results as cached numbers. "
    "Write /app/quantities.xlsx."
)


def test_memo_docx_states_current_and_area(tmp_path: Path) -> None:
    _run(tmp_path, _MEMO)
    text = _docx_text(tmp_path / "memo.docx")
    current = 75_000.0 / (math.sqrt(3.0) * 400.0 * 0.9)
    drop = 0.025 * 400.0
    area = math.sqrt(3.0) * current * 1.724e-8 * 55.0 / drop * 1e6
    assert _close(text, current)
    assert _close(text, area)


_ORDINARY = (
    "Write a short cable-sizing memo as a Word document. The feeder is three-phase, "
    "75 kW, 400 V line to line, power factor of 0.9, and 55 metres of copper with resistivity "
    "of 1.724e-8 ohm metres. Hold the voltage drop to 2.5% of 400 V. Line current "
    "is power divided by the square root of 3, the voltage and the power factor. Area "
    "comes from the drop equation, square root of 3 times current times resistivity "
    "times length, divided by the allowed drop. State the line current in amperes and "
    "the minimum copper area in mm2. Write /app/memo.docx."
)


def test_ordinary_wording_states_amperes_and_area(tmp_path: Path) -> None:
    _run(tmp_path, _ORDINARY)
    text = _docx_text(tmp_path / "memo.docx")
    assert "amperes" in text
    assert "mm2" in text
    current = 75_000.0 / (math.sqrt(3.0) * 400.0 * 0.9)
    assert _close(text, current)


def test_office_packages_use_a_fixed_zip_timestamp() -> None:
    first = docx_bytes("Line current is 1.000000 amperes. Minimum copper area is 2.000000 mm2.\n")
    second = docx_bytes("Line current is 1.000000 amperes. Minimum copper area is 2.000000 mm2.\n")
    assert first == second
    with zipfile.ZipFile(io.BytesIO(first)) as archive:
        assert [info.date_time for info in archive.infolist()] == [(1980, 1, 1, 0, 0, 0)] * len(archive.infolist())


def test_json_reply_leaves_an_existing_table(tmp_path: Path) -> None:
    original = b"reading_id,settlement_mm\n1,1.5\n"
    (tmp_path / "readings.csv").write_bytes(original)
    instruction = (
        "Summarise every row of /app/readings.csv. Stream the file. Write /app/summary.json with n, mean and n_above.\n"
    )
    body = '{"n": 1, "mean": 1.5, "n_above": 0}\n'
    task = TaskMessage(instruction=instruction, workdir="/app")
    model = ScriptedModel([ModelReply(content=body, input_tokens=3, output_tokens=2, model="scripted")])
    outcome = asyncio.run(HARNESS.run(task, LocalBridge(tmp_path, task), model, FakeClock()))
    assert outcome.error is None
    assert (tmp_path / "readings.csv").read_bytes() == original
    assert (tmp_path / "summary.json").read_text() == body


def test_workbook_keeps_live_formulas(tmp_path: Path) -> None:
    _run(tmp_path, _SHEET)
    cells = _cells(tmp_path / "quantities.xlsx")
    assert cells["B1"] == (None, 48.0)
    assert cells["B2"] == (None, 12500.0)
    assert cells["B3"] == (None, 0.62)
    assert cells["B4"][0] == "B1*B2*B3/1000"
    assert cells["B5"][0] == "B4*1.15"


def _run(tmp_path: Path, instruction: str) -> None:
    task = TaskMessage(instruction=instruction, workdir="/app")
    model = ScriptedModel(
        [ModelReply(content="plain text is not an office file\n", input_tokens=4, output_tokens=2, model="scripted")]
    )
    outcome = asyncio.run(HARNESS.run(task, LocalBridge(tmp_path, task), model, FakeClock()))
    assert outcome.error is None


def _docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        root = ElementTree.fromstring(archive.read("word/document.xml"))
    return "".join(node.text or "" for node in root.iter(f"{_W}t"))


def _cells(path: Path) -> dict[str, tuple[str | None, float | None]]:
    with zipfile.ZipFile(path) as archive:
        root = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    found: dict[str, tuple[str | None, float | None]] = {}
    for node in root.iter(f"{_S}c"):
        ref = node.attrib.get("r", "").upper()
        formula = node.find(f"{_S}f")
        value = node.find(f"{_S}v")
        formula_text = formula.text if formula is not None else None
        number = float(value.text) if formula_text is None and value is not None and value.text else None
        found[ref] = (formula_text, number)
    return found


def _close(text: str, expected: float) -> bool:
    numbers = [float(match) for match in re.findall(r"\d+(?:\.\d+)?", text)]
    return any(abs(value - expected) <= 0.01 * max(abs(expected), 1e-12) for value in numbers)
