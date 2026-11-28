from __future__ import annotations

import hashlib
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
    root = workdir.rstrip("/") + "/.ledger_adaptive/wheels"
    for art in artifacts_for(paths):
        dest = f"{root}/{art.name}"
        stamp_path = f"{root}/{art.name}.sha256"
        digest = hashlib.sha256(art.payload).hexdigest().encode("ascii")
        have = await bridge.read_file(stamp_path)
        body = await bridge.read_file(dest)
        if have == digest and body == art.payload:
            continue
        await bridge.write_file(dest, art.payload)
        await bridge.write_file(stamp_path, digest)
