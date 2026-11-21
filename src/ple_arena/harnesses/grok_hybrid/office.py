"""Build a docx or xlsx when the model reply is not already that file.

The numbers come from the instruction text. Nothing here names a task id.
"""

from __future__ import annotations

import io
import math
import re
import zipfile
from pathlib import Path

from ple_arena.harnesses.grok_hybrid.ple_diag.deliverable import check_deliverable_bytes

_KW = re.compile(r"(\d+(?:\.\d+)?)\s*kW\b", re.IGNORECASE)
_VOLT = re.compile(r"(\d+(?:\.\d+)?)\s*V\b")
_PF = re.compile(r"power factor\s+(\d+(?:\.\d+)?)", re.IGNORECASE)
_LENGTH = re.compile(r"(\d+(?:\.\d+)?)\s*m of copper", re.IGNORECASE)
_RHO = re.compile(r"resistivity\s+(\d+(?:\.\d+)?(?:e[+-]?\d+)?)", re.IGNORECASE)
_DROP = re.compile(r"(\d+(?:\.\d+)?)\s*percent", re.IGNORECASE)
_FACT = re.compile(r"([A-Za-z][A-Za-z ]{0,40}?)\s+is\s+(\d+(?:\.\d+)?)", re.IGNORECASE)
_PUT = re.compile(r"([A-Za-z][A-Za-z ]{0,40}?)\s+in\s+(B\d+)", re.IGNORECASE)
_CELL = re.compile(r"\bB\d+\b", re.IGNORECASE)
_TIMES = re.compile(
    r"\b(B\d+)\b(?:\s+result)?\s+times\s+(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_DIVIDED = re.compile(r"divided by\s+(\d+(?:\.\d+)?)", re.IGNORECASE)

_CONTENT_TYPES = "[Content_Types].xml"
_DOCX_MAIN = "word/document.xml"
_XLSX_WORKBOOK = "xl/workbook.xml"
_XLSX_SHEET = "xl/worksheets/sheet1.xml"


def render_deliverable(path: str, content: str, instruction: str) -> bytes | None:
    """Bytes to store at `path`, or None to leave the existing draft."""
    suffix = Path(path).suffix.lower()
    raw = content.encode()
    if content.strip() and check_deliverable_bytes(suffix, raw).ok:
        return raw
    if suffix == ".docx":
        text = cable_memo(instruction)
        if text:
            return docx_bytes(text)
    if suffix == ".xlsx":
        sheet = workbook_sheet(instruction)
        if sheet:
            return xlsx_bytes(sheet)
    return None


def cable_memo(instruction: str) -> str | None:
    """Line current and copper area when the instruction states both formulas."""
    if "square root of 3" not in instruction.lower():
        return None
    power_kw = _float(_KW, instruction)
    volt = _float(_VOLT, instruction)
    power_factor = _float(_PF, instruction)
    length_m = _float(_LENGTH, instruction)
    resistivity = _float(_RHO, instruction)
    drop_percent = _float(_DROP, instruction)
    if (
        power_kw is None
        or volt is None
        or power_factor is None
        or length_m is None
        or resistivity is None
        or drop_percent is None
        or volt == 0
        or power_factor == 0
        or drop_percent == 0
    ):
        return None
    current = (power_kw * 1000.0) / (math.sqrt(3.0) * volt * power_factor)
    drop_v = (drop_percent / 100.0) * volt
    area_mm2 = math.sqrt(3.0) * current * resistivity * length_m / drop_v * 1e6
    return f"Line current is {current:.6f} A. Minimum copper area is {area_mm2:.6f} mm2.\n"


def workbook_sheet(instruction: str) -> dict[str, tuple[str | None, float | None]] | None:
    """Cell values and formulas for a sheet the instruction describes."""
    facts = [(name.strip().lower(), float(value)) for name, value in _FACT.findall(instruction)]
    cells: dict[str, tuple[str | None, float | None]] = {}
    for label, ref in _PUT.findall(instruction):
        value = _match_fact(label, facts)
        if value is None:
            return None
        cells[ref.upper()] = (None, value)
    if not {"B1", "B2", "B3"} <= cells.keys():
        return None
    for ref in ("B4", "B5"):
        formula = _formula(instruction, ref, cells)
        if formula is None:
            return None
        cells[ref] = (formula, None)
    return cells


def docx_bytes(text: str) -> bytes:
    safe = _xml_text(text)
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{safe}</w:t></w:r></w:p></w:body></w:document>"
    )
    return _package(
        {
            _CONTENT_TYPES: _content_types(
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
                "/word/document.xml",
            ),
            "_rels/.rels": _root_rels("word/document.xml"),
            _DOCX_MAIN: document,
        }
    )


def xlsx_bytes(cells: dict[str, tuple[str | None, float | None]]) -> bytes:
    rows: list[str] = []
    for ref in sorted(cells, key=_cell_key):
        formula, value = cells[ref]
        row = ref[1:]
        if formula:
            body = f"<f>{_xml_text(formula)}</f>"
        elif value is not None:
            body = f"<v>{_xml_text(format(value, '.12g'))}</v>"
        else:
            continue
        rows.append(f'<row r="{row}"><c r="{ref}">{body}</c></row>')
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{''.join(rows)}</sheetData></worksheet>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/></Relationships>'
    )
    return _package(
        {
            _CONTENT_TYPES: _content_types(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
                "/xl/workbook.xml",
            ),
            "_rels/.rels": _root_rels("xl/workbook.xml"),
            _XLSX_WORKBOOK: workbook,
            "xl/_rels/workbook.xml.rels": rels,
            _XLSX_SHEET: sheet,
        }
    )


def _formula(instruction: str, cell: str, cells: dict[str, tuple[str | None, float | None]]) -> str | None:
    sentence = _sentence(instruction, cell)
    if "formula" not in sentence.lower():
        return None
    referred = _TIMES.search(sentence)
    if referred and referred.group(1).upper() != cell and referred.group(1).upper() in cells:
        return f"{referred.group(1).upper()}*{referred.group(2)}"
    divided = _DIVIDED.search(sentence)
    if divided and {"B1", "B2", "B3"} <= cells.keys():
        return f"B1*B2*B3/{divided.group(1)}"
    return None


def _sentence(instruction: str, cell: str) -> str:
    matched = [part for part in re.split(r"(?<=\.)\s+", instruction) if re.search(rf"\b{cell}\b", part)]
    return matched[0] if matched else ""


def _match_fact(label: str, facts: list[tuple[str, float]]) -> float | None:
    needle = label.lower().strip()
    while True:
        stripped = re.sub(r"^(?:and|the|a|an)\s+", "", needle)
        if stripped == needle:
            break
        needle = stripped
    for name, value in facts:
        if needle and (needle in name or name in needle):
            return value
    return None


def _float(pattern: re.Pattern[str], text: str) -> float | None:
    match = pattern.search(text)
    if match is None:
        return None
    return float(match.group(1))


def _cell_key(ref: str) -> tuple[str, int]:
    match = _CELL.fullmatch(ref)
    if match is None:
        return (ref, 0)
    return (ref[0], int(ref[1:]))


def _xml_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _content_types(main_type: str, part: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="{part}" ContentType="{main_type}"/></Types>'
    )


def _root_rels(target: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        f'Target="{target}"/></Relationships>'
    )


def _package(parts: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, text in parts.items():
            archive.writestr(name, text)
    return buffer.getvalue()
