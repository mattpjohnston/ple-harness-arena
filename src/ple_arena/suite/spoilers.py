from __future__ import annotations

import json
import math
import re
import zipfile
from collections.abc import Sequence
from pathlib import Path

FORBIDDEN_WORDS = (
    "trap",
    "formula",
    "convert",
    "conversion",
    "hidden",
    "spoiler",
    "hard constraint",
)

# Structured inputs are allowed to contain the numbers a solver must read.
# Comments, filenames, task.json, and every other file are not.
_DATA_SUFFIXES = {".pdf", ".csv", ".xlsx", ".ifc", ".sse"}
_NUMBER = re.compile(r"(?<![A-Za-z0-9.])[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?(?![A-Za-z0-9])")
_COMMENT = re.compile(
    r"/\*[\s\S]*?\*/|<!--[\s\S]*?-->|(?<!:)//[^\n]*|(?:^|\s)#(?!\d+=)[^\n]*|^%[^\n]*",
    re.MULTILINE,
)
_ESCAPES = {
    ord("n"): "\n",
    ord("r"): "\r",
    ord("t"): "\t",
    ord("b"): "\b",
    ord("f"): "\f",
    ord("("): "(",
    ord(")"): ")",
    ord("\\"): "\\",
}


def spoiler_hits(instruction: str, disclosures: Sequence[str], answers: Sequence[object]) -> tuple[str, ...]:
    """Words, spec lines, and answer values an instruction must not contain."""
    hits: list[str] = []
    lowered = instruction.lower()
    hits.extend(word for word in FORBIDDEN_WORDS if word in lowered)
    hits.extend(line for line in disclosures if line and line in instruction)
    found = _answer_hit(instruction, answers)
    if found is not None:
        hits.append(found)
    return tuple(hits)


def pdf_literals(data: bytes) -> tuple[str, ...]:
    """Decoded PDF literal strings, including escaped parentheses."""
    texts: list[str] = []
    index = 0
    while index < len(data):
        if data[index] != 0x28:
            index += 1
            continue
        literal, index = _read_literal(data, index + 1)
        if literal:
            texts.append(literal)
    return tuple(texts)


def _read_literal(data: bytes, index: int) -> tuple[str, int]:
    depth = 1
    chars: list[str] = []
    while index < len(data) and depth:
        current = data[index]
        index += 1
        if current == 0x5C:
            piece, index = _escape(data, index)
            chars.append(piece)
            continue
        if current == 0x28:
            depth += 1
            chars.append("(")
            continue
        if current == 0x29:
            depth -= 1
            if depth:
                chars.append(")")
            continue
        chars.append(chr(current))
    return "".join(chars), index


def _escape(data: bytes, index: int) -> tuple[str, int]:
    if index >= len(data):
        return "", index
    escaped = data[index]
    index += 1
    mapped = _ESCAPES.get(escaped)
    if mapped is not None:
        return mapped, index
    if not 48 <= escaped <= 55:
        return chr(escaped), index
    digits = bytearray((escaped,))
    while index < len(data) and len(digits) < 3 and 48 <= data[index] <= 55:
        digits.append(data[index])
        index += 1
    return chr(int(digits, 8)), index


def task_leaks(task_dir: Path) -> tuple[str, ...]:
    """Answer leaks in the instruction, task.json, filenames, comments, and other files."""
    payload = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
    reference = json.loads((task_dir / "reference" / "design.json").read_text(encoding="utf-8"))
    answers = tuple(reference.values())
    pdf = task_dir / "workspace" / "spec.pdf"
    disclosures = pdf_literals(pdf.read_bytes()) if pdf.is_file() else ()
    instruction = payload.get("instruction", "")
    if not isinstance(instruction, str):
        instruction = ""
    hits = list(spoiler_hits(instruction, disclosures, answers))
    task_text = (task_dir / "task.json").read_text(encoding="utf-8")
    meta = _answer_hit(task_text, answers)
    if meta is not None:
        hits.append(f"task.json: {meta}")
    workspace = task_dir / "workspace"
    if workspace.is_dir():
        for path in sorted(item for item in workspace.rglob("*") if item.is_file()):
            hits.extend(_file_hits(path, answers))
    return tuple(hits)


def _file_hits(path: Path, answers: Sequence[object]) -> tuple[str, ...]:
    hits: list[str] = []
    named = _answer_hit(path.name, answers)
    if named is not None:
        hits.append(f"filename {path.name}: {named}")
    body = _body(path)
    noted = _answer_hit("\n".join(_COMMENT.findall(body)), answers)
    if noted is not None:
        hits.append(f"comment {path.name}: {noted}")
    if path.suffix.lower() not in _DATA_SUFFIXES:
        leaked = _answer_hit(body, answers)
        if leaked is not None:
            hits.append(f"file {path.name}: {leaked}")
    return tuple(hits)


def _body(path: Path) -> str:
    if path.suffix.lower() == ".xlsx":
        return _xlsx_xml(path)
    if path.suffix.lower() == ".pdf":
        return path.read_bytes().decode("latin-1")
    return path.read_text(encoding="utf-8")


def _xlsx_xml(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        parts = [archive.read(name).decode("utf-8") for name in archive.namelist() if name.endswith(".xml")]
    return "\n".join(parts)


def _answer_hit(text: str, answers: Sequence[object]) -> str | None:
    for answer in answers:
        if isinstance(answer, str) and answer and _has_token(text, answer):
            return answer
    return _number_hit(text, answers)


def _has_token(text: str, token: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])", text) is not None


def _number_hit(text: str, answers: Sequence[object]) -> str | None:
    for literal in _NUMBER.findall(text):
        parsed = float(literal)
        if not _finite(parsed):
            continue
        for answer in answers:
            if isinstance(answer, bool) or not isinstance(answer, int | float):
                continue
            if isinstance(answer, float) and not _finite(answer):
                continue
            if math.isclose(parsed, float(answer), rel_tol=1e-9, abs_tol=1e-9):
                return literal
    return None


def _finite(value: float) -> bool:
    return math.isfinite(value)
