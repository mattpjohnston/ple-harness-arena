from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass

_SUFFIXES = "csv|docx|html|ifc|json|md|pdf|pptx|py|txt|xlsx|xml|yaml|yml"
_PATH = re.compile(
    r"(?<![\w./-])((?:/[\w.-]+)+\.(?:" + _SUFFIXES + r")|(?:[\w.-]+/)*[\w.-]+\.(?:" + _SUFFIXES + r"))\b",
    re.IGNORECASE,
)
_WRITE = re.compile(r"\bwrite\b", re.IGNORECASE)
_LITERAL = re.compile(r"containing the line (.+?)(?= and a line\b| and the\b|\.)", re.IGNORECASE)
_PREFIX = re.compile(r"a line that starts with ([A-Za-z_][A-Za-z0-9_]*:)", re.IGNORECASE)
_CSV = re.compile(r"with the header (\S+) and the row (\S+)", re.IGNORECASE)
_WITH = re.compile(r"\bwith ([^.]+)", re.IGNORECASE)
_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_STEP_TOKEN = re.compile(r"\b(IFC[A-Z0-9]+)\b")
_FIELD = re.compile(r'"([A-Za-z_][A-Za-z0-9_]*)"\s*:\s*(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)')
_SENTENCE = re.compile(r"(?<=\.)\s+")


@dataclass(frozen=True)
class LiteralLine:
    path: str
    text: str


@dataclass(frozen=True)
class PrefixLine:
    path: str
    prefix: str


@dataclass(frozen=True)
class CsvRecord:
    path: str
    header: str
    row: str


@dataclass(frozen=True)
class JsonKeys:
    path: str
    keys: tuple[str, ...]


type Clause = LiteralLine | PrefixLine | CsvRecord | JsonKeys


@dataclass(frozen=True)
class TaskSpec:
    paths: tuple[str, ...]
    clauses: tuple[Clause, ...]
    step_tokens: tuple[str, ...]
    metre_length: bool


def parse_spec(instruction: str) -> TaskSpec:
    paths: list[str] = []
    clauses: list[Clause] = []
    for sentence in _sentences(instruction):
        if _WRITE.search(sentence) is None:
            continue
        named = _paths(sentence)
        for path in named:
            if path not in paths:
                paths.append(path)
        _clauses(sentence, named, clauses)
    low = instruction.lower()
    return TaskSpec(
        paths=tuple(paths),
        clauses=tuple(clauses),
        step_tokens=tuple(dict.fromkeys(_STEP_TOKEN.findall(instruction))),
        metre_length="lengthunit" in low and "metre" in low and "millimetre" in low,
    )


def score_files(files: Mapping[str, bytes], spec: TaskSpec) -> int:
    return sum(path_points(path, files.get(path), spec) for path in spec.paths)


def path_points(path: str, data: bytes | None, spec: TaskSpec) -> int:
    if data is None or not data.strip():
        return 0
    text = data.decode("utf-8", errors="replace")
    points = 1
    for clause in spec.clauses:
        if clause.path == path and _clause_ok(clause, text):
            points += 1
    if path.endswith(".ifc"):
        for token in spec.step_tokens:
            if token in text:
                points += 1
        if spec.metre_length and _metre_ok(text):
            points += 1
    return points


def model_overlay(parent: Mapping[str, bytes], reply: str, spec: TaskSpec) -> dict[str, bytes]:
    out = dict(parent)
    body = reply.encode()
    text = reply.lstrip()
    if text.startswith("ISO-10303-21;") and "END-ISO-10303-21;" in text:
        for path in spec.paths:
            if path.endswith(".ifc") and path_points(path, body, spec) > path_points(path, out.get(path), spec):
                out[path] = body
    if not _json_object(reply):
        return out
    json_paths = [path for path in spec.paths if path.endswith(".json")]
    for path in json_paths:
        if len(json_paths) != 1 and _keys_for(spec, path) is None:
            continue
        if path_points(path, body, spec) > path_points(path, out.get(path), spec):
            out[path] = body
    return out


def critique(parent: Mapping[str, bytes], reply: str, spec: TaskSpec) -> dict[str, bytes]:
    current = model_overlay(parent, reply, spec)
    for _round in range(3):
        proposed = _apply_clauses(current, reply, spec)
        if score_files(proposed, spec) <= score_files(current, spec):
            return current
        current = proposed
    return current


def _apply_clauses(files: Mapping[str, bytes], reply: str, spec: TaskSpec) -> dict[str, bytes]:
    out = dict(files)
    values = _field_text(reply, out)
    for path in spec.paths:
        proposed = _synthesize(path, spec, values)
        if proposed is None:
            continue
        if path_points(path, proposed, spec) > path_points(path, out.get(path), spec):
            out[path] = proposed
    return out


def _synthesize(path: str, spec: TaskSpec, values: Mapping[str, str]) -> bytes | None:
    if path.endswith(".csv"):
        records = [clause for clause in spec.clauses if isinstance(clause, CsvRecord) and clause.path == path]
        if len(records) == 1:
            record = records[0]
            return f"{record.header}\n{record.row}\n".encode()
        return None
    if not path.endswith((".md", ".txt")):
        return None
    lines: list[str] = []
    for clause in spec.clauses:
        if clause.path != path:
            continue
        if isinstance(clause, LiteralLine):
            lines.append(clause.text)
        elif isinstance(clause, PrefixLine):
            value = values.get(clause.prefix[:-1])
            if value is not None:
                lines.append(f"{clause.prefix} {value}")
    if not lines:
        return None
    return ("\n".join(lines) + "\n").encode()


def _field_text(reply: str, files: Mapping[str, bytes]) -> dict[str, str]:
    found: dict[str, str] = {}
    blobs = [reply]
    blobs.extend(data.decode("utf-8", errors="replace") for data in files.values())
    for blob in blobs:
        for match in _FIELD.finditer(blob):
            found.setdefault(match.group(1), match.group(2))
    return found


def _sentences(instruction: str) -> list[str]:
    return [part.strip() for part in _SENTENCE.split(instruction) if part.strip()]


def _paths(sentence: str) -> list[str]:
    found: list[str] = []
    for match in _PATH.finditer(sentence):
        path = _normalize(match.group(1))
        if path and path not in found:
            found.append(path)
    return found


def _normalize(path: str) -> str:
    text = path.strip().strip("`")
    if text.startswith("/app/"):
        return text[len("/app/") :]
    if text.startswith("/"):
        return text[1:]
    return text


def _clauses(sentence: str, paths: list[str], clauses: list[Clause]) -> None:
    text_path = _one(paths, (".md", ".txt"))
    literal = _LITERAL.search(sentence)
    if text_path is not None and literal is not None:
        clauses.append(LiteralLine(text_path, literal.group(1).strip()))
    prefix = _PREFIX.search(sentence)
    if text_path is not None and prefix is not None:
        clauses.append(PrefixLine(text_path, prefix.group(1)))
    csv_path = _one(paths, (".csv",))
    table = _CSV.search(sentence)
    if csv_path is not None and table is not None:
        clauses.append(CsvRecord(csv_path, table.group(1).rstrip("."), table.group(2).rstrip(".")))
    json_path = _one(paths, (".json",))
    keys = _json_keys(sentence)
    if json_path is not None and keys is not None:
        clauses.append(JsonKeys(json_path, keys))


def _one(paths: list[str], suffixes: tuple[str, ...]) -> str | None:
    matched = [path for path in paths if path.endswith(suffixes)]
    if len(matched) == 1:
        return matched[0]
    if len(paths) == 1 and paths[0].endswith(suffixes):
        return paths[0]
    return None


def _json_keys(sentence: str) -> tuple[str, ...] | None:
    match = _WITH.search(sentence)
    if match is None:
        return None
    tail = match.group(1).strip()
    if tail.lower().startswith("the "):
        return None
    keys: list[str] = []
    for part in re.split(r",| and ", tail):
        token = part.strip()
        if _KEY.fullmatch(token) is None:
            return None
        keys.append(token)
    if len(keys) < 2:
        return None
    return tuple(keys)


def _keys_for(spec: TaskSpec, path: str) -> tuple[str, ...] | None:
    for clause in spec.clauses:
        if isinstance(clause, JsonKeys) and clause.path == path:
            return clause.keys
    return None


def _clause_ok(clause: Clause, text: str) -> bool:
    if isinstance(clause, LiteralLine):
        return clause.text in text
    if isinstance(clause, PrefixLine):
        return any(line.startswith(clause.prefix) and line[len(clause.prefix) :].strip() for line in text.splitlines())
    if isinstance(clause, CsvRecord):
        lines = [line.strip() for line in text.splitlines()]
        return clause.header in lines and clause.row in lines
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return False
    return isinstance(data, dict) and all(key in data and data[key] is not None for key in clause.keys)


def _metre_ok(text: str) -> bool:
    return "LENGTHUNIT" in text and ".METRE." in text and "MILLI" not in text


def _json_object(text: str) -> bool:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return False
    return isinstance(data, dict)
