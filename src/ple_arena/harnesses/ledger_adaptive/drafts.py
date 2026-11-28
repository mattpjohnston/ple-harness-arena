from __future__ import annotations

import re
import zipfile
from io import BytesIO

from ple_arena.interface import Bridge

_SUFFIXES = "xlsx|pptx|docx|yaml|html|json|ifc|csv|pdf|xml|txt|yml|py|md"
_PATH_RE = re.compile(rf"(?i)(?<![\w.-])((?:/[\w.-]+)+\.(?:{_SUFFIXES})|(?:[\w.-]+/)*[\w.-]+\.(?:{_SUFFIXES}))")
_WRITE_VERB = re.compile(r"(?i)\b(?:write|deliver|save|produce|output|create|emit|deliverable)\b")
_READ_VERB = re.compile(r"(?i)\b(?:read|input|given|provided|source|using|via)\b")
_IFC = (
    b"ISO-10303-21;\nHEADER;\nFILE_SCHEMA(('IFC4'));\nENDSEC;\nDATA;\n"
    b"#1=IFCORGANIZATION($,'ledger_adaptive',$,$,$);\nENDSEC;\nEND-ISO-10303-21;\n"
)
_OFFICE_MEMBER = {".xlsx": "xl/workbook.xml", ".docx": "word/document.xml", ".pptx": "ppt/presentation.xml"}


def discover_deliverables(instruction: str, workdir: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    root = workdir.rstrip("/")
    for match in _PATH_RE.finditer(instruction):
        path = _deliverable_path(match.group(1), root)
        if path is None or path in seen or not _is_output(instruction[: match.start()], path):
            continue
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
        return _pdf()
    if dotted == ".ifc":
        return _IFC
    if dotted == ".json":
        return b"{}"
    return b"Draft.\n"


async def ensure_drafts(bridge: Bridge, paths: list[str]) -> None:
    for path in paths:
        try:
            existing = await bridge.read_file(path)
        except Exception:
            continue
        if existing is not None:
            continue
        try:
            await bridge.write_file(path, draft_bytes(path))
        except Exception:
            continue


def _deliverable_path(raw: str, root: str) -> str | None:
    if "\x00" in raw or "\\" in raw:
        return None
    path = raw if raw.startswith("/") else f"{root}/{raw}"
    parts = [part for part in path.split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        return None
    if not path.startswith("/"):
        path = f"/{path}"
    if not path.startswith(f"{root}/"):
        return None
    return path


def _is_output(prefix: str, path: str) -> bool:
    writes = list(_WRITE_VERB.finditer(prefix))
    reads = list(_READ_VERB.finditer(prefix))
    last_write = writes[-1].start() if writes else -1
    last_read = reads[-1].start() if reads else -1
    if last_write >= 0 and last_write >= last_read:
        return True
    if last_read >= 0:
        return False
    return "/out/" in path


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


def _pdf() -> bytes:
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>\nendobj\n",
    ]
    header = b"%PDF-1.4\n"
    body = b""
    offsets = [0]
    cursor = len(header)
    for obj in objects:
        offsets.append(cursor)
        body += obj
        cursor += len(obj)
    rows = [f"{offset:010d} 00000 n " for offset in offsets[1:]]
    xref = "xref\n0 4\n0000000000 65535 f \n" + "".join(f"{row}\n" for row in rows)
    trailer = f"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n{cursor}\n%%EOF\n"
    return header + body + xref.encode("ascii") + trailer.encode("ascii")
