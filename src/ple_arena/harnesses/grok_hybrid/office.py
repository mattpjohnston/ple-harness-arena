"""Pass through a reply that is already a valid deliverable.

Plain text is not wrapped into a docx. The instruction is not read.
Nothing here names a task or a formula.
"""

from __future__ import annotations

from pathlib import Path

from ple_arena.harnesses.grok_hybrid.ple_diag.deliverable import check_deliverable_bytes, text_document


def render_deliverable(path: str, content: str, instruction: str = "") -> bytes | None:
    """Bytes to store at `path`, or None when the reply is not that file."""
    del instruction
    suffix = Path(path).suffix.lower()
    raw = content.encode()
    if content.strip() and check_deliverable_bytes(suffix, raw).ok:
        return raw
    return None


def docx_bytes(text: str) -> bytes:
    """A minimal docx package around `text`, used by the tests."""
    data = text_document(".docx", text)
    if data is None:
        msg = "docx rendering returned no bytes"
        raise ValueError(msg)
    return data
