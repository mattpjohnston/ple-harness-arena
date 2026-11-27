from __future__ import annotations

import re
from pathlib import Path

from ple_arena.harnesses.grok_hybrid.ple_diag.deliverable import check_deliverable_bytes, package_zip

_CELL = re.compile(r"\bB\d+\b", re.IGNORECASE)

_CONTENT_TYPES = "[Content_Types].xml"
_DOCX_MAIN = "word/document.xml"
_XLSX_WORKBOOK = "xl/workbook.xml"
_XLSX_SHEET = "xl/worksheets/sheet1.xml"


def render_deliverable(path: str, content: str) -> bytes | None:
    """Bytes to store at `path`, or None to leave the existing draft."""
    suffix = Path(path).suffix.lower()
    raw = content.encode()
    if content.strip() and check_deliverable_bytes(suffix, raw).ok:
        return raw
    return None


def docx_bytes(text: str) -> bytes:
    safe = _xml_text(text)
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{safe}</w:t></w:r></w:p></w:body></w:document>"
    )
    return package_zip(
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
    return package_zip(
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
