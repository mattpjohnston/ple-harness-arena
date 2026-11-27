"""Build a docx when the model reply is text, and pass through a file the model already formed.

The instruction is not read. Nothing here names a task or a formula.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

from ple_arena.harnesses.grok_hybrid.ple_diag.deliverable import check_deliverable_bytes

_CONTENT_TYPES = "[Content_Types].xml"
_DOCX_MAIN = "word/document.xml"


def render_deliverable(path: str, content: str, instruction: str) -> bytes | None:
    """Bytes to store at `path`, or None when the reply is not that file."""
    del instruction
    suffix = Path(path).suffix.lower()
    raw = content.encode()
    if content.strip() and check_deliverable_bytes(suffix, raw).ok:
        return raw
    if suffix == ".docx" and content.strip():
        return docx_bytes(content)
    return None


def docx_bytes(text: str) -> bytes:
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{_xml_text(text)}</w:t></w:r></w:p></w:body></w:document>"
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
