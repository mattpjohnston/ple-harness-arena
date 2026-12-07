"""Paths and checks named by the task instruction.

A block like this asks for a check on a file:

    [diagnostics]
    mesh: mesh.json
    units: units.json

Requested output paths outside the block become deliverable checks. Mentioned
input files are tracked separately so supplied inputs are not treated as outputs.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

CheckKind = Literal["units", "mesh", "stability", "deliverable"]

_SUFFIX = r"docx|xlsx|pptx|pdf|csv|json|md|txt|yaml|yml|py|html|xml|ifc"
_PATH = re.compile(
    rf"(?<![\w./-])(/(?:[\w.-]+/)*[\w.-]+\.(?:{_SUFFIX})|(?:[\w.-]+/)*[\w.-]+\.(?:{_SUFFIX}))\b",
    re.IGNORECASE,
)
_INPUT_LINE = re.compile(r"^\s*(?:inputs?|sources?|given|supplied|data)\s*[:=]\s*(.+?)\s*$", re.IGNORECASE)
_OUTPUT_LINE = re.compile(r"^\s*(?:deliverables?|outputs?|write|save)\s*[:=]\s*(.+?)\s*$", re.IGNORECASE)
_OUTPUT_WORDS = (
    r"write|writes|writing|save|saves|saving|output|outputs|deliverables?|deliver|delivers|"
    r"produce|produces|create|creates|generate|generates|export|exports|store|stores|emit|emits|render|renders"
)
_OUTPUT_HEADING = re.compile(rf"^\s*(?:#{{1,6}}\s*)?(?:{_OUTPUT_WORDS})\s*:?\s*$", re.IGNORECASE)
_SENTENCE_SPLIT = re.compile(r"[;!?]\s+|\.(?=\s|$)")
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_OUTPUT_CUE = re.compile(rf"\b(?:{_OUTPUT_WORDS})\b", re.IGNORECASE)
_TRANSFORM_CUE = re.compile(r"\b(?:convert|converts|transform|transforms)\b", re.IGNORECASE)
_INPUT_CUE = re.compile(
    r"\b(?:read|reads|reading|from|of|given|supplied|provided|existing|inputs?|sources?|"
    r"inspect|inspects|parse|parses|stream|streams|summari[sz]e|summari[sz]es|analy[sz]e|analy[sz]es|"
    r"check|checks|review|reviews|verify|verifies|evaluate|evaluates|using|use|uses|open|opens|based\s+on)\b",
    re.IGNORECASE,
)
_TARGET_PREP = re.compile(r"\b(?:to|into|as)\s+(?:(?:the|a|an)\s+(?:file\s+)?)?$", re.IGNORECASE)


@dataclass(frozen=True)
class CheckSpec:
    kind: CheckKind
    path: str
    limits: tuple[tuple[str, float], ...] = ()


@dataclass(frozen=True)
class TaskPlan:
    checks: tuple[CheckSpec, ...]
    outputs: tuple[str, ...]
    inputs: tuple[str, ...]
    has_diagnostics_block: bool = False


def normalize_path(path: str, workdir: str = "/app") -> str:
    text = path.strip().strip("`").strip().replace("\\", "/")
    if not text:
        return ""
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if ".." in parts:
        return ""
    root = [part for part in workdir.strip().replace("\\", "/").split("/") if part]
    if text.startswith("/"):
        if parts[: len(root)] != root:
            return ""
        parts = parts[len(root) :]
    if not parts or ".." in parts:
        return ""
    return "/".join(parts)


def has_diagnostics(instruction: str) -> bool:
    return parse_plan(instruction).has_diagnostics_block


def parse_checks(instruction: str) -> tuple[CheckSpec, ...]:
    return parse_plan(instruction).checks


def parse_plan(instruction: str, workdir: str = "/app") -> TaskPlan:
    explicit, prose_lines, has_block = _split_diagnostics_block(instruction, workdir)
    explicit_paths = {spec.path for spec in explicit}
    raw_outputs: list[str] = [spec.path for spec in explicit if spec.kind == "deliverable"]
    raw_inputs: list[str] = []

    in_output_list = False
    for line in prose_lines:
        if not line.strip():
            in_output_list = False
            continue
        input_line = _INPUT_LINE.match(line)
        if input_line:
            in_output_list = False
            raw_inputs.extend(_paths_in(input_line.group(1), workdir))
            continue
        output_line = _OUTPUT_LINE.match(line)
        if output_line:
            in_output_list = True
            raw_outputs.extend(_paths_in(output_line.group(1), workdir))
            continue
        if _OUTPUT_HEADING.match(line):
            in_output_list = True
            continue
        if in_output_list and _LIST_ITEM.match(line):
            raw_outputs.extend(_paths_in(line, workdir))
            continue
        in_output_list = False
        line_outputs, line_inputs = _classify_prose_line(line, workdir)
        raw_outputs.extend(line_outputs)
        raw_inputs.extend(line_inputs)

    non_deliverable_explicit = {spec.path for spec in explicit if spec.kind != "deliverable"}
    outputs = _unique(path for path in raw_outputs if path not in non_deliverable_explicit)
    output_set = set(outputs)
    inputs = _unique(path for path in raw_inputs if path not in explicit_paths and path not in output_set)
    checks = (*explicit, *(CheckSpec("deliverable", path) for path in outputs if path not in explicit_paths))
    return TaskPlan(checks=checks, outputs=outputs, inputs=inputs, has_diagnostics_block=has_block)


def with_check(
    checks: tuple[CheckSpec, ...],
    kind: CheckKind,
    path: str,
    workdir: str = "/app",
) -> tuple[CheckSpec, ...]:
    normalized = normalize_path(path, workdir)
    if not normalized or any(existing.kind == kind and existing.path == normalized for existing in checks):
        return checks
    return (*checks, CheckSpec(kind, normalized))


def _split_diagnostics_block(instruction: str, workdir: str) -> tuple[list[CheckSpec], list[str], bool]:
    explicit: list[CheckSpec] = []
    prose_lines: list[str] = []
    in_block = False
    has_block = False
    for line in instruction.splitlines():
        stripped = line.strip()
        if stripped.lower() == "[diagnostics]":
            in_block = True
            has_block = True
            continue
        if in_block:
            if stripped == "":
                if explicit:
                    in_block = False
                continue
            if stripped.startswith("#"):
                continue
            kind_text, sep, raw_value = stripped.partition(":")
            kind = _kind(kind_text.strip().lower())
            if sep == ":" and kind is not None:
                path, limits = _parse_target(raw_value, workdir)
                if path:
                    explicit.append(CheckSpec(kind, path, limits))
                continue
            in_block = False
        prose_lines.append(line)
    return explicit, prose_lines, has_block


def _classify_prose_line(line: str, workdir: str) -> tuple[list[str], list[str]]:
    outputs: list[str] = []
    inputs: list[str] = []
    for sentence in _SENTENCE_SPLIT.split(line):
        role: Literal["input", "output"] | None = None
        saw_output = False
        cursor = 0
        for match in _PATH.finditer(sentence):
            segment = sentence[cursor : match.start()]
            cursor = match.end()
            role, saw_output = mention_role(segment, saw_output=saw_output, current=role)
            path = normalize_path(match.group(1), workdir)
            if not path:
                continue
            if role == "output":
                outputs.append(path)
            else:
                inputs.append(path)
    return outputs, inputs


def mention_role(
    segment: str,
    *,
    saw_output: bool,
    current: Literal["input", "output"] | None,
) -> tuple[Literal["input", "output"], bool]:
    out_pos = _last_end(_OUTPUT_CUE, segment)
    in_pos = _last_end(_INPUT_CUE, segment)
    transformed = _TRANSFORM_CUE.search(segment) is not None
    seen_output = saw_output or out_pos is not None or transformed
    target_match = _TARGET_PREP.search(segment)
    direct_output = out_pos is not None and (in_pos is None or out_pos > in_pos)
    targeted_output = seen_output and target_match is not None and (in_pos is None or target_match.start() >= in_pos)
    if direct_output or targeted_output:
        return "output", seen_output
    if in_pos is not None or transformed or current != "output":
        return "input", seen_output
    return "output", seen_output


def _paths_in(text: str, workdir: str) -> list[str]:
    paths: list[str] = []
    for match in _PATH.finditer(text):
        path = normalize_path(match.group(1), workdir)
        if path:
            paths.append(path)
    return paths


def _last_end(pattern: re.Pattern[str], text: str) -> int | None:
    pos: int | None = None
    for match in pattern.finditer(text):
        pos = match.end()
    return pos


def _unique(paths: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for path in paths:
        if path and path not in seen:
            seen.add(path)
            ordered.append(path)
    return tuple(ordered)


def _parse_target(raw_value: str, workdir: str) -> tuple[str, tuple[tuple[str, float], ...]]:
    tokens = raw_value.strip().split()
    if not tokens:
        return "", ()
    path = normalize_path(tokens[0], workdir)
    limits: list[tuple[str, float]] = []
    for token in tokens[1:]:
        key, sep, number = token.partition("=")
        if sep != "=" or not key:
            continue
        try:
            parsed = float(number)
        except ValueError:
            continue
        if math.isfinite(parsed):
            limits.append((key.strip(), parsed))
    return path, tuple(limits)


def _kind(text: str) -> CheckKind | None:
    if text == "units":
        return "units"
    if text == "mesh":
        return "mesh"
    if text == "stability":
        return "stability"
    if text == "deliverable":
        return "deliverable"
    return None
