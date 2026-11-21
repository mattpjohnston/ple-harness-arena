"""Deliverable paths parsed from the task instruction, and a valid draft for each suffix.

The suffix table is the one place that knows how a format opens. The run loop asks
it for bytes and for a yes or no. It does not grow a branch per format.
"""

from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

_SUFFIXES = (
    "csv",
    "docx",
    "html",
    "ifc",
    "json",
    "md",
    "pdf",
    "pptx",
    "py",
    "txt",
    "xlsx",
    "xml",
    "yaml",
    "yml",
)
_HEADINGS = frozenset({"deliverables", "deliverable files", "files to write", "files to produce"})
_PATH_RE = re.compile(
    "(?:(?<=^)|(?<=[\\s`\"'(-]))"
    "((?:/[\\w.-]+)+\\.(?:" + "|".join(_SUFFIXES) + ")|(?:[\\w.-]+/)*[\\w.-]+\\.(?:" + "|".join(_SUFFIXES) + "))"
    "(?![\\w.])",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass(frozen=True)
class Deliverable:
    path: str
    suffix: str


def parse_deliverables(instruction: str) -> tuple[Deliverable, ...]:
    """Paths named under a deliverables heading, or backtick and bare paths if there is none."""
    section = _section(instruction)
    found = _paths(section) if section is not None else []
    if not found:
        found = _paths(instruction)
    unique: list[str] = []
    for path in found:
        if path not in unique:
            unique.append(path)
    return tuple(Deliverable(path=path, suffix=Path(path).suffix.lower()) for path in unique)


def draft_bytes(item: Deliverable, instruction: str) -> bytes:
    writer = _WRITERS.get(item.suffix, _text_draft)
    return writer(item, instruction)


def opens(suffix: str, data: bytes) -> bool:
    check = _OPENERS.get(suffix)
    if check is None:
        return _opens_text(data)
    return check(data)


def task_path(workdir: str, named: str) -> str:
    if named.startswith("/"):
        return named
    return workdir.rstrip("/") + "/" + named.lstrip("./")


def match_deliverable(path: str, deliverables: tuple[Deliverable, ...]) -> Deliverable | None:
    clean = path.replace("\\", "/").rstrip("/")
    for item in deliverables:
        named = item.path.replace("\\", "/").rstrip("/")
        if clean == named or clean.endswith("/" + named):
            return item
    return None


def _section(instruction: str) -> str | None:
    lines = instruction.splitlines()
    start: int | None = None
    for index, line in enumerate(lines):
        if _heading_name(line) is not None:
            start = index + 1
            break
    if start is None:
        return None
    body: list[str] = []
    for line in lines[start:]:
        if line.strip() == "" and body:
            break
        if line.startswith("#") and body:
            break
        body.append(line)
    return "\n".join(body)


def _heading_name(line: str) -> str | None:
    text = line.strip()
    if text.startswith("#"):
        text = text.lstrip("#").strip()
    if text.endswith(":"):
        text = text[:-1].strip()
    key = text.lower()
    if key in _HEADINGS:
        return key
    return None


def _paths(text: str) -> list[str]:
    found: list[str] = []
    for match in _PATH_RE.finditer(text):
        start = match.start(1)
        if start >= 3 and text[start - 3 : start] == "://":
            continue
        found.append(match.group(1))
    return found


def _excerpt(instruction: str) -> str:
    stripped = instruction.strip()
    if not stripped:
        return "Rough draft."
    return stripped.splitlines()[0][:180]


def _xml_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _text_draft(item: Deliverable, instruction: str) -> bytes:
    return f"# {item.path}\n\nRough draft.\n\nTask: {_excerpt(instruction)}\n".encode()


def _json_draft(item: Deliverable, instruction: str) -> bytes:
    payload = {
        "status": "draft",
        "deliverable": item.path,
        "summary": _excerpt(instruction),
        "items": [],
    }
    return (json.dumps(payload, indent=2) + "\n").encode()


def _csv_draft(item: Deliverable, instruction: str) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["name", "value", "note"])
    writer.writerow([item.path, "0", _excerpt(instruction)])
    return buffer.getvalue().encode()


def _xml_draft(item: Deliverable, instruction: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<draft>"
        "<status>rough</status>"
        f"<deliverable>{_xml_escape(item.path)}</deliverable>"
        f"<summary>{_xml_escape(_excerpt(instruction))}</summary>"
        "</draft>\n"
    ).encode()


def _html_draft(item: Deliverable, instruction: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<html><head><title>"
        f"{_xml_escape(item.path)}</title></head><body><p>Rough draft.</p><p>"
        f"{_xml_escape(_excerpt(instruction))}</p></body></html>\n"
    ).encode()


def _py_draft(item: Deliverable, _instruction: str) -> bytes:
    return f'"""Draft for {item.path}."""\n\n\ndef main() -> None:\n    return\n'.encode()


def _yaml_draft(item: Deliverable, _instruction: str) -> bytes:
    name = json.dumps(item.path)
    return f"status: draft\nname: {name}\n".encode()


def _pdf_draft(item: Deliverable, _instruction: str) -> bytes:
    safe = "".join(ch for ch in item.path if 32 <= ord(ch) < 127 and ch not in "()")
    stream = f"BT /F1 24 Tf 72 720 Td ({safe or 'Draft'}) Tj ET".encode("ascii")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Count 1 /Kids [3 0 R] >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Length "
        + str(len(stream)).encode("ascii")
        + b" >>\nstream\n"
        + stream
        + b"\nendstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    header = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"
    body = bytearray(header)
    offsets = [0]
    for obj in objects:
        offsets.append(len(body))
        body.extend(obj)
    xref_at = len(body)
    size = len(offsets)
    body.extend(f"xref\n0 {size}\n".encode("ascii"))
    body.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        body.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    body.extend(f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode("ascii"))
    return bytes(body)


def _ifc_draft(item: Deliverable, _instruction: str) -> bytes:
    name = item.path.replace("'", "''")
    return (
        "ISO-10303-21;\n"
        "HEADER;\n"
        "FILE_DESCRIPTION(('ViewDefinition [CoordinationView]'),'2;1');\n"
        f"FILE_NAME('{name}','',(''),(''),'time_budget','time_budget','');\n"
        "FILE_SCHEMA(('IFC4'));\n"
        "ENDSEC;\n"
        "DATA;\n"
        "ENDSEC;\n"
        "END-ISO-10303-21;\n"
    ).encode()


def _xlsx_draft(item: Deliverable, instruction: str) -> bytes:
    title = _xml_escape(item.path)
    summary = _xml_escape(_excerpt(instruction))
    return _ooxml(
        {
            "[Content_Types].xml": _content_types(
                (
                    "/xl/workbook.xml",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
                ),
                (
                    "/xl/worksheets/sheet1.xml",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml",
                ),
            ),
            "_rels/.rels": _package_rels("xl/workbook.xml"),
            "xl/workbook.xml": (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets><sheet name="Draft" sheetId="1" r:id="rId1"/></sheets></workbook>'
            ),
            "xl/_rels/workbook.xml.rels": _office_rels(
                "rId1",
                "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet",
                "worksheets/sheet1.xml",
            ),
            "xl/worksheets/sheet1.xml": (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                f'<row r="1"><c r="A1" t="inlineStr"><is><t>{title}</t></is></c>'
                f'<c r="B1" t="inlineStr"><is><t>{summary}</t></is></c></row>'
                "</sheetData></worksheet>"
            ),
        }
    )


def _docx_draft(item: Deliverable, instruction: str) -> bytes:
    text = _xml_escape(f"Rough draft for {item.path}. {_excerpt(instruction)}")
    return _ooxml(
        {
            "[Content_Types].xml": _content_types(
                (
                    "/word/document.xml",
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
                ),
            ),
            "_rels/.rels": _package_rels("word/document.xml"),
            "word/document.xml": (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
            ),
        }
    )


def _pptx_draft(item: Deliverable, instruction: str) -> bytes:
    text = _xml_escape(f"Rough draft for {item.path}. {_excerpt(instruction)}")
    return _ooxml(
        {
            "[Content_Types].xml": _content_types(
                (
                    "/ppt/presentation.xml",
                    "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
                ),
                (
                    "/ppt/slides/slide1.xml",
                    "application/vnd.openxmlformats-officedocument.presentationml.slide+xml",
                ),
            ),
            "_rels/.rels": _package_rels("ppt/presentation.xml"),
            "ppt/presentation.xml": (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst></p:presentation>'
            ),
            "ppt/_rels/presentation.xml.rels": _office_rels(
                "rId1",
                "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide",
                "slides/slide1.xml",
            ),
            "ppt/slides/slide1.xml": (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                f'<p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/>'
                f"<p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>"
                f"<p:sp><p:txBody><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp>"
                "</p:spTree></p:cSld></p:sld>"
            ),
        }
    )


def _content_types(*overrides: tuple[str, str]) -> str:
    rows = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
    ]
    for part, content_type in overrides:
        rows.append(f'<Override PartName="{part}" ContentType="{content_type}"/>')
    rows.append("</Types>")
    return "".join(rows)


def _package_rels(target: str) -> str:
    return _office_rels(
        "rId1",
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument",
        target,
    )


def _office_rels(rel_id: str, rel_type: str, target: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="{rel_id}" Type="{rel_type}" Target="{target}"/>'
        "</Relationships>"
    )


def _ooxml(parts: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, payload in parts.items():
            archive.writestr(name, payload)
    return buffer.getvalue()


def _opens_text(data: bytes) -> bool:
    try:
        text = data.decode()
    except UnicodeDecodeError:
        return False
    return text.strip() != ""


def _opens_json(data: bytes) -> bool:
    try:
        json.loads(data.decode())
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return True


def _opens_csv(data: bytes) -> bool:
    try:
        text = data.decode()
    except UnicodeDecodeError:
        return False
    rows = list(csv.reader(io.StringIO(text)))
    return bool(rows) and bool(rows[0])


def _opens_xml(data: bytes) -> bool:
    try:
        ElementTree.fromstring(data.decode())
    except (UnicodeDecodeError, ElementTree.ParseError):
        return False
    return True


def _opens_py(data: bytes) -> bool:
    try:
        source = data.decode()
    except UnicodeDecodeError:
        return False
    try:
        compile(source, "<deliverable>", "exec")
    except SyntaxError:
        return False
    return source.strip() != ""


def _opens_yaml(data: bytes) -> bool:
    try:
        text = data.decode()
    except UnicodeDecodeError:
        return False
    lines = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    return bool(lines) and all(":" in line for line in lines)


def _opens_pdf(data: bytes) -> bool:
    if not data.startswith(b"%PDF-") or b"%%EOF" not in data:
        return False
    marker = b"\nstartxref\n"
    index = data.rfind(marker)
    if index < 0:
        return False
    rest = data[index + len(marker) :]
    digits = rest.split(b"\n", 1)[0].strip()
    if not digits.isdigit():
        return False
    offset = int(digits)
    return data[offset : offset + 4] == b"xref"


def _opens_ifc(data: bytes) -> bool:
    try:
        text = data.decode()
    except UnicodeDecodeError:
        return False
    return text.startswith("ISO-10303-21;") and "END-ISO-10303-21;" in text


def _opens_zip(required: tuple[str, ...]) -> Callable[[bytes], bool]:
    def check(data: bytes) -> bool:
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                names = set(archive.namelist())
                if not set(required).issubset(names):
                    return False
                for name in required:
                    if name.endswith(".xml"):
                        ElementTree.fromstring(archive.read(name))
        except (zipfile.BadZipFile, ElementTree.ParseError, KeyError):
            return False
        return True

    return check


_WRITERS: dict[str, Callable[[Deliverable, str], bytes]] = {
    ".csv": _csv_draft,
    ".docx": _docx_draft,
    ".html": _html_draft,
    ".ifc": _ifc_draft,
    ".json": _json_draft,
    ".pdf": _pdf_draft,
    ".pptx": _pptx_draft,
    ".py": _py_draft,
    ".xlsx": _xlsx_draft,
    ".xml": _xml_draft,
    ".yaml": _yaml_draft,
    ".yml": _yaml_draft,
}

_OPENERS: dict[str, Callable[[bytes], bool]] = {
    ".csv": _opens_csv,
    ".docx": _opens_zip(("[Content_Types].xml", "word/document.xml")),
    ".html": _opens_xml,
    ".ifc": _opens_ifc,
    ".json": _opens_json,
    ".pdf": _opens_pdf,
    ".pptx": _opens_zip(("[Content_Types].xml", "ppt/presentation.xml", "ppt/slides/slide1.xml")),
    ".py": _opens_py,
    ".xlsx": _opens_zip(("[Content_Types].xml", "xl/workbook.xml", "xl/worksheets/sheet1.xml")),
    ".xml": _opens_xml,
    ".yaml": _opens_yaml,
    ".yml": _opens_yaml,
}
