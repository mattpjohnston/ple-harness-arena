"""Open the deliverable formats graders read directly: md, txt, csv, json, docx, xlsx."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from .report import Finding, Report

_MAX_MEMBERS = 64
_MAX_MEMBER_BYTES = 2_000_000
_CONTENT_TYPES = "[Content_Types].xml"
_DOCX_MAIN = "word/document.xml"
_XLSX_WORKBOOK = "xl/workbook.xml"
_XLSX_SHEET = "xl/worksheets/sheet1.xml"


def check_deliverable_path(path: Path) -> Report:
    if not path.is_file():
        return Report.from_findings((Finding("open", False, "file is missing"),))
    try:
        data = path.read_bytes()
    except OSError as exc:
        return Report.from_findings((Finding("open", False, str(exc)),))
    return check_deliverable_bytes(path.suffix, data)


def check_deliverable_bytes(suffix: str, data: bytes) -> Report:
    kind = suffix.lower()
    checkers = {
        ".md": _check_text,
        ".txt": _check_text,
        ".csv": _check_csv,
        ".json": _check_json,
        ".docx": _check_docx,
        ".xlsx": _check_xlsx,
    }
    checker = checkers.get(kind)
    if checker is None:
        return Report.from_findings((Finding("open", False, f"unsupported suffix {suffix}"),))
    try:
        checker(data)
    except ValueError as exc:
        return Report.from_findings((Finding("open", False, str(exc)),))
    return Report.from_findings((Finding("open", True, f"opened {kind or 'file'}"),))


def draft_bytes(suffix: str) -> bytes | None:
    kind = suffix.lower()
    if kind in (".md", ".txt"):
        return b"Draft pending diagnostic review.\n"
    if kind == ".csv":
        return b"item,value\npending,0\n"
    if kind == ".json":
        return b'{"status":"draft"}\n'
    if kind == ".docx":
        return _docx("Draft pending diagnostic review.")
    if kind == ".xlsx":
        return _xlsx("Draft pending diagnostic review.")
    return None


def _check_text(data: bytes) -> None:
    try:
        text = data.decode("utf-8")
    except UnicodeError as exc:
        msg = "not utf-8 text"
        raise ValueError(msg) from exc
    if not text.strip():
        msg = "file is empty"
        raise ValueError(msg)


def _check_csv(data: bytes) -> None:
    _check_text(data)
    rows = list(csv.reader(io.StringIO(data.decode("utf-8"))))
    if not any(any(cell.strip() for cell in row) for row in rows):
        msg = "csv has no rows"
        raise ValueError(msg)


def _check_json(data: bytes) -> None:
    try:
        json.loads(data.decode("utf-8"))
    except UnicodeError as exc:
        msg = "not utf-8 text"
        raise ValueError(msg) from exc
    except json.JSONDecodeError as exc:
        msg = f"invalid json: {exc.msg}"
        raise ValueError(msg) from exc


def _check_docx(data: bytes) -> None:
    _parse_xml(_zip_read(data, _CONTENT_TYPES))
    _parse_xml(_zip_read(data, _DOCX_MAIN))


def _check_xlsx(data: bytes) -> None:
    _parse_xml(_zip_read(data, _CONTENT_TYPES))
    _parse_xml(_zip_read(data, _XLSX_WORKBOOK))
    _parse_xml(_zip_read(data, _XLSX_SHEET))


def _zip_read(data: bytes, name: str) -> bytes:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > _MAX_MEMBERS:
                msg = "package has too many parts"
                raise ValueError(msg)
            for info in infos:
                if info.file_size > _MAX_MEMBER_BYTES:
                    msg = "package part is too large"
                    raise ValueError(msg)
            try:
                payload = archive.read(name)
            except KeyError as exc:
                msg = f"missing {name}"
                raise ValueError(msg) from exc
    except zipfile.BadZipFile as exc:
        msg = "not a zip package"
        raise ValueError(msg) from exc
    return payload


def _parse_xml(data: bytes) -> None:
    lowered = data.lower()
    if b"<!doctype" in lowered or b"<!entity" in lowered:
        msg = "document type declarations are refused"
        raise ValueError(msg)
    try:
        ElementTree.fromstring(data)
    except ElementTree.ParseError as exc:
        msg = f"invalid xml: {exc}"
        raise ValueError(msg) from exc


def _docx(text: str) -> bytes:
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


def _xlsx(text: str) -> bytes:
    safe = _xml_text(text)
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>'
        f"{safe}</t></is></c></row></sheetData></worksheet>"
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


def _xml_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _package(parts: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, text in parts.items():
            archive.writestr(name, text)
    return buffer.getvalue()
