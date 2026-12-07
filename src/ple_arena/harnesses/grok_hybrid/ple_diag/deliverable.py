"""Open the deliverable formats graders read directly."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from .report import Finding, Report

_MAX_MEMBERS = 512
_MAX_MEMBER_BYTES = 32_000_000
_CSV_FIELD_LIMIT = 10_000_000
_TEXT_SUFFIXES = {".md", ".txt", ".yaml", ".yml", ".py", ".html", ".xml", ".ifc"}
_CONTENT_TYPES = "[Content_Types].xml"
_DOCX_MAIN = "word/document.xml"
_XLSX_WORKBOOK = "xl/workbook.xml"
_XLSX_SHEET = "xl/worksheets/sheet1.xml"
_DRAFT_TEXT = "Draft pending diagnostic review."
_ZIP_STAMP = (1980, 1, 1, 0, 0, 0)
_DOCX_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_XLSX_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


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
        ".csv": _check_csv,
        ".json": _check_json,
        ".docx": _check_docx,
        ".xlsx": _check_xlsx,
        ".pptx": _check_pptx,
        ".pdf": _check_pdf,
        **dict.fromkeys(_TEXT_SUFFIXES, _check_text),
    }
    checker = checkers.get(kind)
    if checker is None:
        return Report.from_findings((Finding("open", False, f"unsupported suffix {suffix}"),))
    try:
        checker(data)
    except ValueError as exc:
        return Report.from_findings((Finding("open", False, str(exc)),))
    opened = Finding("open", True, f"opened {kind or 'file'}")
    if is_draft_placeholder(kind, data):
        return Report.from_findings(
            (opened, Finding("format", False, "deliverable is still the generated draft placeholder"))
        )
    return Report.from_findings(
        (opened, Finding("format", True, "format check passed (non-draft; content not verified)"))
    )


def draft_bytes(suffix: str) -> bytes | None:
    kind = suffix.lower()
    if kind in _TEXT_SUFFIXES and kind != ".ifc":
        return f"{_DRAFT_TEXT}\n".encode()
    if kind == ".csv":
        return b"item,value\npending,0\n"
    if kind == ".json":
        return b'{"status":"draft"}\n'
    if kind == ".docx":
        return _docx(_DRAFT_TEXT)
    if kind == ".xlsx":
        return _xlsx(_DRAFT_TEXT)
    return None


def is_draft_placeholder(suffix: str, data: bytes) -> bool:
    kind = suffix.lower()
    draft = draft_bytes(kind)
    if draft is not None and data == draft:
        return True
    detectors = {
        ".csv": _is_csv_placeholder,
        ".json": _is_json_placeholder,
        ".docx": _is_docx_placeholder,
        ".xlsx": _is_xlsx_placeholder,
        **dict.fromkeys(_TEXT_SUFFIXES, _is_text_placeholder),
    }
    detector = detectors.get(kind)
    return detector(data) if detector is not None else False


def _is_text_placeholder(data: bytes) -> bool:
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        return False
    text = text.strip().lstrip("#").strip()
    return text.lower() == _DRAFT_TEXT.lower()


def _csv_rows(text: str) -> list[list[str]]:
    previous = csv.field_size_limit()
    csv.field_size_limit(max(previous, _CSV_FIELD_LIMIT))
    try:
        return list(csv.reader(io.StringIO(text)))
    except csv.Error as exc:
        msg = f"invalid csv: {exc}"
        raise ValueError(msg) from exc
    finally:
        csv.field_size_limit(previous)


def _is_csv_placeholder(data: bytes) -> bool:
    rows = [[cell.strip() for cell in row] for row in _csv_rows(data.decode("utf-8"))]
    non_empty = [row for row in rows if any(row)]
    return non_empty == [["item", "value"], ["pending", "0"]]


def _is_json_placeholder(data: bytes) -> bool:
    return json.loads(data.decode("utf-8")) == {"status": "draft"}


def _is_docx_placeholder(data: bytes) -> bool:
    try:
        root = ElementTree.fromstring(_zip_read(data, _DOCX_MAIN))
    except (ValueError, zipfile.BadZipFile, ElementTree.ParseError):
        return False
    text = "".join(node.text or "" for node in root.iter(f"{_DOCX_NS}t")).strip()
    return not text or text.lower() == _DRAFT_TEXT.lower()


def _is_xlsx_placeholder(data: bytes) -> bool:
    try:
        names = _worksheet_names(data)
        if not names:
            return False
        return all(_sheet_is_placeholder(_zip_read(data, name)) for name in names)
    except (ValueError, zipfile.BadZipFile, ElementTree.ParseError):
        return False


def _sheet_is_placeholder(sheet: bytes) -> bool:
    root = ElementTree.fromstring(sheet)
    formulas = [node.text.strip() for node in root.iter(f"{_XLSX_NS}f") if node.text and node.text.strip()]
    if formulas:
        return False
    texts = [
        node.text.strip()
        for tag in (f"{_XLSX_NS}t", f"{_XLSX_NS}v")
        for node in root.iter(tag)
        if node.text and node.text.strip()
    ]
    return not texts or (len(texts) == 1 and texts[0].lower() == _DRAFT_TEXT.lower())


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
    rows = _csv_rows(data.decode("utf-8"))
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
    names = _worksheet_names(data)
    if not names:
        msg = "workbook has no worksheets"
        raise ValueError(msg)
    for name in names:
        _parse_xml(_zip_read(data, name))


def _check_pptx(data: bytes) -> None:
    _parse_xml(_zip_read(data, _CONTENT_TYPES))
    _parse_xml(_zip_read(data, "ppt/presentation.xml"))


def _check_pdf(data: bytes) -> None:
    if not data.startswith(b"%PDF-"):
        msg = "not a pdf"
        raise ValueError(msg)


def _worksheet_names(data: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return sorted(
            name for name in archive.namelist() if name.startswith("xl/worksheets/") and name.endswith(".xml")
        )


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


def package_zip(parts: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, text in parts.items():
            info = zipfile.ZipInfo(filename=name, date_time=_ZIP_STAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 0
            archive.writestr(info, text.encode())
    return buffer.getvalue()


def text_document(suffix: str, text: str) -> bytes | None:
    kind = suffix.lower()
    if kind == ".docx":
        return _docx(text)
    if kind == ".xlsx":
        return _xlsx(text)
    return None


def _package(parts: dict[str, str]) -> bytes:
    return package_zip(parts)
