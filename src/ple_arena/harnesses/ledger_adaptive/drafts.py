from __future__ import annotations

import re
import zipfile
from io import BytesIO

from ple_arena.interface import Bridge

_SUFFIXES = "xlsx|pptx|docx|yaml|html|json|ifc|csv|pdf|xml|txt|yml|py|md"
_PATH_RE = re.compile(rf"(?<![\w.-])((?:/[\w.-]+)+\.(?:{_SUFFIXES})|(?:[\w.-]+/)*[\w.-]+\.(?:{_SUFFIXES}))")

_PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
_IFC = b"ISO-10303-21;\nHEADER;\nFILE_SCHEMA(('IFC4'));\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"
_OFFICE_MEMBER = {".xlsx": "xl/workbook.xml", ".docx": "word/document.xml", ".pptx": "ppt/presentation.xml"}


def discover_deliverables(instruction: str, workdir: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    root = workdir.rstrip("/")
    for match in _PATH_RE.finditer(instruction):
        raw = match.group(1)
        path = raw if raw.startswith("/") else f"{root}/{raw}"
        if path not in seen:
            seen.add(path)
            found.append(path)
    if not found:
        found.append(f"{root}/out/answer.md")
    return found


def draft_bytes(path: str) -> bytes:
    suffix = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    dotted = f".{suffix}"
    if dotted in _OFFICE_MEMBER:
        return _office(_OFFICE_MEMBER[dotted])
    if dotted == ".pdf":
        return _PDF
    if dotted == ".ifc":
        return _IFC
    if dotted == ".json":
        return b"{}"
    return b"Draft.\n"


async def ensure_drafts(bridge: Bridge, paths: list[str]) -> None:
    for path in paths:
        if await bridge.read_file(path) is None:
            await bridge.write_file(path, draft_bytes(path))


def _office(member: str) -> bytes:
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/{member}" ContentType="application/xml"/>'
        "</Types>"
    )
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zipped:
        zipped.writestr("[Content_Types].xml", content_types)
        zipped.writestr(member, "<root/>")
    return buf.getvalue()
