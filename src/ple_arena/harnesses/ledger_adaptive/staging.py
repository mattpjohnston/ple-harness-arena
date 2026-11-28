from __future__ import annotations

import hashlib
import shlex
from dataclasses import dataclass
from pathlib import Path

from ple_arena.interface import Bridge


@dataclass(frozen=True)
class Artifact:
    name: str
    suffixes: frozenset[str]
    payload: bytes


ARTIFACTS = (
    Artifact("base_marker.txt", frozenset(), b"ledger_adaptive staging v1\n"),
    Artifact("pdf_note.txt", frozenset({".pdf"}), b"pdf parse is a header plus an EOF marker\n"),
    Artifact("xlsx_note.txt", frozenset({".xlsx"}), b"xlsx is a zip package\n"),
    Artifact("docx_note.txt", frozenset({".docx"}), b"docx is a zip package\n"),
    Artifact("ifc_note.txt", frozenset({".ifc"}), b"ifc is an ISO-10303-21 text file\n"),
)


def artifacts_for(paths: list[str]) -> tuple[Artifact, ...]:
    suffixes = {Path(path).suffix.lower() for path in paths}
    return tuple(art for art in ARTIFACTS if not art.suffixes or art.suffixes & suffixes)


async def stage_artifacts(bridge: Bridge, workdir: str, paths: list[str]) -> None:
    if _wheel_file(workdir, "base_marker.txt") is None:
        return
    if await _linked(bridge, ".ledger_adaptive") or await _linked(bridge, ".ledger_adaptive/wheels"):
        return
    for art in artifacts_for(paths):
        dest = _wheel_file(workdir, art.name)
        if dest is None:
            continue
        rel = f".ledger_adaptive/wheels/{art.name}"
        if await _linked(bridge, rel) or await _linked(bridge, f"{rel}.sha256"):
            continue
        digest = hashlib.sha256(art.payload).hexdigest().encode("ascii")
        try:
            have = await bridge.read_file(f"{dest}.sha256")
            body = await bridge.read_file(dest)
        except Exception:
            continue
        if have == digest and body == art.payload:
            continue
        if await _put(bridge, dest, art.payload):
            await _put(bridge, f"{dest}.sha256", digest)


def _wheel_file(workdir: str, name: str) -> str | None:
    if "\x00" in workdir or "\x00" in name or "/" in name or "\\" in name or name in {"", ".", ".."}:
        return None
    root = workdir.replace("\\", "/").rstrip("/")
    if not root.startswith("/") or any(part == ".." for part in root.split("/")):
        return None
    return f"{root}/.ledger_adaptive/wheels/{name}"


async def _linked(bridge: Bridge, rel: str) -> bool:
    quoted = shlex.quote(rel)
    try:
        result = await bridge.exec(f"if test -L {quoted}; then printf SYMLINK; else printf OK; fi")
    except Exception:
        return True
    return "SYMLINK" in result.output or "OK" not in result.output


async def _put(bridge: Bridge, path: str, payload: bytes) -> bool:
    try:
        return bool(await bridge.write_file(path, payload))
    except Exception:
        return False
