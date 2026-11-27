"""Word memo. Both the line current and the copper area have to be present."""

from __future__ import annotations

import math
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from ple_arena.suite.grading import GradeResult, make_result, rel_close

POWER_W = 75_000.0
VOLT = 400.0
POWER_FACTOR = 0.9
LENGTH_M = 55.0
RESISTIVITY = 1.724e-8
DROP_FRACTION = 0.025
_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def grade(workdir: Path) -> GradeResult:
    text = _docx_text(workdir / "memo.docx")
    if text is None:
        return make_result(0.0, hard_constraints_met=False)
    current, area_mm2 = _targets()
    found = [float(match) for match in _NUMBER.findall(text)]
    has_current = any(rel_close(value, current, 0.01) for value in found)
    has_area = any(rel_close(value, area_mm2, 0.01) for value in found)
    if has_current and has_area:
        return make_result(1.0, hard_constraints_met=True)
    if has_current or has_area:
        return make_result(0.5, hard_constraints_met=False)
    return make_result(0.2, hard_constraints_met=False)


def _targets() -> tuple[float, float]:
    current = POWER_W / (math.sqrt(3.0) * VOLT * POWER_FACTOR)
    drop = DROP_FRACTION * VOLT
    area_m2 = math.sqrt(3.0) * current * RESISTIVITY * LENGTH_M / drop
    return current, area_m2 * 1e6


def _docx_text(path: Path) -> str | None:
    if not path.is_file() or not zipfile.is_zipfile(path):
        return None
    try:
        with zipfile.ZipFile(path) as archive:
            xml = archive.read("word/document.xml")
        root = ElementTree.fromstring(xml)
    except (KeyError, ElementTree.ParseError, zipfile.BadZipFile):
        return None
    paragraphs: list[str] = []
    for paragraph in root.iter(f"{_NS}p"):
        parts = [node.text or "" for node in paragraph.iter(f"{_NS}t")]
        paragraphs.append("".join(parts))
    return "\n".join(paragraphs)
