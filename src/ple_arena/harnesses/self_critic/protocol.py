from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

STALL_CRITIQUE_CAP = 24
RESERVE_FRACTION = 0.05
MIN_RESERVE_SEC = 1.0
PROMPT_CHARS = 100_000
REGISTER_NAME = "constraint_register.json"

_DELIVERABLE = re.compile(r"Deliverable:\s+(\S+)", re.IGNORECASE)
_BULLET = re.compile(r"[-*]\s+(\S+)")
_HEADERS = frozenset({"deliverables:", "deliverable files:"})


@dataclass(frozen=True)
class Constraint:
    id: str
    statement: str
    hard: bool


@dataclass(frozen=True)
class Defect:
    constraint_id: str
    path: str
    detail: str


@dataclass(frozen=True)
class Critique:
    constraints: tuple[Constraint, ...]
    defects: tuple[Defect, ...]
    unreadable: bool = False

    def hard_defects(self) -> tuple[Defect, ...]:
        if self.unreadable:
            return self.defects
        hard_ids = {constraint.id for constraint in self.constraints if constraint.hard}
        return tuple(defect for defect in self.defects if defect.constraint_id in hard_ids)

    def hard_defect_count(self) -> int:
        return len(self.hard_defects())


@dataclass(frozen=True)
class ReviewedVersion:
    index: int
    files: tuple[tuple[str, bytes], ...]
    hard_defects: int


def critique_reserve_seconds(remaining: float | None) -> float:
    if remaining is None:
        return 0.0
    return max(MIN_RESERVE_SEC, remaining * RESERVE_FRACTION)


def normalise_path(path: str, workdir: str) -> str:
    if path.startswith("/"):
        return path
    return workdir.rstrip("/") + "/" + path.removeprefix("./")


def register_path(workdir: str) -> str:
    return normalise_path(REGISTER_NAME, workdir)


def parse_deliverable_paths(instruction: str, workdir: str) -> tuple[str, ...]:
    found: list[str] = []
    lines = instruction.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        one = _DELIVERABLE.fullmatch(line)
        if one:
            found.append(normalise_path(one.group(1), workdir))
            index += 1
            continue
        if line.casefold() in _HEADERS:
            index += 1
            while index < len(lines):
                bullet = lines[index].strip()
                if not bullet:
                    break
                item = _BULLET.fullmatch(bullet)
                if item is None:
                    break
                found.append(normalise_path(item.group(1), workdir))
                index += 1
            continue
        index += 1
    if not found:
        found.append(normalise_path("deliverable.md", workdir))
    return _dedupe(found)


def parse_worker_files(content: str | None, workdir: str) -> tuple[tuple[str, bytes], ...]:
    obj = _json_object(content)
    if obj is None:
        return ()
    files = obj.get("files")
    if not isinstance(files, list):
        return ()
    parsed: list[tuple[str, bytes]] = []
    for item in files:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        text = item.get("content")
        if isinstance(path, str) and path and isinstance(text, str):
            parsed.append((normalise_path(path, workdir), text.encode()))
    return tuple(parsed)


def parse_critique(content: str | None) -> Critique:
    obj = _json_object(content)
    if obj is None or not isinstance(obj.get("constraints"), list) or not isinstance(obj.get("defects"), list):
        return Critique(
            constraints=(),
            defects=(
                Defect(
                    constraint_id="unreadable",
                    path="",
                    detail="Critic reply was not a JSON object with constraints and defects.",
                ),
            ),
            unreadable=True,
        )
    return Critique(constraints=_constraints(obj["constraints"]), defects=_defects(obj["defects"]))


def pick_best(versions: Sequence[ReviewedVersion]) -> ReviewedVersion | None:
    if not versions:
        return None
    return min(versions, key=lambda version: (version.hard_defects, version.index))


def file_text(data: bytes) -> str:
    text = data.decode("utf-8", errors="replace")
    if len(text) <= PROMPT_CHARS:
        return text
    return text[:PROMPT_CHARS] + "\n[truncated]"


def critic_user(instruction: str, files: Sequence[tuple[str, bytes]]) -> str:
    parts = [instruction, ""]
    for path, data in files:
        parts.append(f"FILE {path}")
        parts.append(file_text(data))
        parts.append("")
    return "\n".join(parts).rstrip("\n")


def worker_brief(instruction: str, paths: Sequence[str]) -> str:
    lines = [instruction, "", "Deliverable paths:"]
    lines.extend(f"- {path}" for path in paths)
    return "\n".join(lines)


def worker_fix(critique: Critique, files: Sequence[tuple[str, bytes]]) -> str:
    payload = {
        "hard_defects": [
            {"constraint_id": defect.constraint_id, "path": defect.path, "detail": defect.detail}
            for defect in critique.hard_defects()
        ],
        "files": [{"path": path, "content": file_text(data)} for path, data in files],
    }
    return "Fix every hard-constraint defect. Return the full files JSON.\n" + json.dumps(payload)


def register_document(
    critiques: Sequence[Critique],
    best: ReviewedVersion | None,
    stop: str,
) -> dict[str, Any]:
    return {
        "harness": "self_critic",
        "stop": stop,
        "passed": best is not None and best.hard_defects == 0,
        "kept_pass": None if best is None else best.index,
        "passes": [_critique_record(critique, index) for index, critique in enumerate(critiques, start=1)],
    }


def summarise(stop: str, best: ReviewedVersion | None, paths: Sequence[str], register: str) -> str:
    listed = ", ".join(paths)
    if stop == "passed":
        head = "Critic passed with no hard-constraint defects."
    elif best is None:
        head = "No critique completed. Kept the worker draft."
    elif stop == "time":
        head = f"Critique time budget ended. Kept the reviewed files with {defect_phrase(best.hard_defects)}."
    else:
        head = (
            "Critique stopped before the critic passed. "
            f"Kept the reviewed files with {defect_phrase(best.hard_defects)}."
        )
    return f"{head} Deliverables: {listed}. Constraint register: {register}."


def defect_phrase(count: int) -> str:
    noun = "defect" if count == 1 else "defects"
    return f"{count} hard-constraint {noun}"


def _dedupe(paths: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for path in paths:
        if path not in seen:
            seen.add(path)
            ordered.append(path)
    return tuple(ordered)


def _json_object(content: str | None) -> dict[str, Any] | None:
    if not content:
        return None
    start = content.find("{")
    if start < 0:
        return None
    try:
        value, _end = json.JSONDecoder().raw_decode(content[start:])
    except json.JSONDecodeError:
        return None
    if not isinstance(value, dict):
        return None
    return {str(key): item for key, item in value.items()}


def _constraints(items: list[Any]) -> tuple[Constraint, ...]:
    parsed: list[Constraint] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        identifier = item.get("id")
        statement = item.get("statement")
        if not isinstance(identifier, str) or not identifier or not isinstance(statement, str):
            continue
        hard = item.get("hard", True)
        parsed.append(Constraint(id=identifier, statement=statement, hard=hard if isinstance(hard, bool) else True))
    return tuple(parsed)


def _defects(items: list[Any]) -> tuple[Defect, ...]:
    parsed: list[Defect] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        constraint_id = item.get("constraint_id")
        path = item.get("path")
        detail = item.get("detail")
        if not isinstance(constraint_id, str) or not isinstance(path, str) or not isinstance(detail, str):
            continue
        parsed.append(Defect(constraint_id=constraint_id, path=path, detail=detail))
    return tuple(parsed)


def _critique_record(critique: Critique, index: int) -> dict[str, Any]:
    return {
        "pass": index,
        "hard_defects": critique.hard_defect_count(),
        "constraints": [
            {"id": constraint.id, "statement": constraint.statement, "hard": constraint.hard}
            for constraint in critique.constraints
        ],
        "defects": [
            {"constraint_id": defect.constraint_id, "path": defect.path, "detail": defect.detail}
            for defect in critique.defects
        ],
    }
