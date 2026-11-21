"""Run the dual check and write only figures that survive it."""

from __future__ import annotations

import csv
import io
import json
import math
import re
import shlex
from dataclasses import dataclass
from enum import Enum
from typing import Any

from ple_arena.harnesses.dual_check.units import (
    UnitMismatchError,
    convert_magnitude,
    magnitude_in,
    normalise_units,
    same_dimension,
)
from ple_arena.interface import Bridge, Clock, ModelClient, Outcome, TaskMessage

STOP_MARGIN_SEC = 30.0
MAX_MODEL_CALLS = 4
_EXEC_CAP_SEC = 30
_SCRIPT_BYTES = 100_000

_DELIVERABLE_LINE = re.compile(r"(?i)^\s*(?:deliverables?|write|output|save)\s*[:=]\s*(.+?)\s*$")
_PATH = re.compile(r"(?<![\w./-])((?:/[\w.-]+)+|(?:[\w.-]+/)*[\w.-]+\.(?:md|txt|csv|json|yaml|yml))\b")
_QUANTITY_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,40}\Z")
_PRINTED_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z")

_SYSTEM = """\
You propose the quantities in a calculation. Reply with one JSON object only.

{"quantities": [{
  "name": "moment",
  "expression": "F * L",
  "bindings": {"F": "10*kN", "L": "2*m"},
  "units": "kN*m",
  "script": "print(20)",
  "script_units": "kN*m",
  "tolerance_rel": 1e-6,
  "tolerance_abs": 1e-9,
  "explanation": ""
}]}

The expression is evaluated symbolically with SymPy.
Allowed unit names are N, kN, MN, m, mm, cm, km, s, kg, Pa, kPa, MPa and GPa.
Write products as kN*m.
The script is plain Python, run in the task container, and its last line must be one number in script_units.
Each reply must repeat the full list.
A figure is written only when the symbolic value and the script agree within the tolerance,
or when explanation says why they differ.
kN against N*m is a unit mismatch and that number is not written.
"""

_DRAFT = (
    "# Calculation\n\n"
    "Cross-check draft. A figure is written here only after the symbolic value "
    "and the numerical script agree, or a written explanation accounts for the difference.\n"
)


class Status(Enum):
    AGREED = "agreed"
    EXPLAINED = "explained"
    CONFLICT = "conflict"
    UNIT_MISMATCH = "unit_mismatch"
    FAILED = "failed"


@dataclass(frozen=True)
class Proposal:
    name: str
    expression: str
    bindings: tuple[tuple[str, str], ...]
    units: str
    script: str
    script_units: str
    tolerance_rel: float
    tolerance_abs: float
    explanation: str


@dataclass(frozen=True)
class Verdict:
    name: str
    status: Status
    symbolic: float | None
    numerical: float | None
    units: str
    tolerance_rel: float
    tolerance_abs: float
    explanation: str
    reason: str
    model_note: str

    @property
    def admitted(self) -> bool:
        return self.status in (Status.AGREED, Status.EXPLAINED)


class DualCheck:
    name = "dual_check"

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        paths = deliverable_paths(task.instruction, task.workdir)
        if not await _write(bridge, paths, {path: _draft(path) for path in paths}):
            return Outcome(final_message="Could not write a deliverable.", error="write failed")
        verdicts: list[Verdict] = []
        stopped = _out_of_time(clock)
        if not stopped:
            verdicts, stopped = await _rounds(task, bridge, model, clock)
        await _write(bridge, paths, {path: _render(path, verdicts) for path in paths})
        return Outcome(final_message=_final_message(paths, verdicts, stopped=stopped))


def deliverable_paths(instruction: str, workdir: str) -> list[str]:
    found: list[str] = []
    for line in instruction.splitlines():
        marked = _DELIVERABLE_LINE.match(line)
        if marked:
            found.extend(_PATH.findall(marked.group(1)))
    if not found:
        for match in _PATH.findall(instruction):
            found.append(match)
    if not found:
        root = workdir.rstrip("/") or "/app"
        found.append(f"{root}/deliverable.md")
    unique: list[str] = []
    for path in found:
        if path not in unique:
            unique.append(path)
    return unique


def parse_proposals(text: str) -> list[Proposal]:
    payload = _json_object(text)
    raw_items = payload.get("quantities")
    if not isinstance(raw_items, list) or not raw_items:
        msg = "quantities must be a non-empty list"
        raise ValueError(msg)
    proposals: list[Proposal] = []
    names: set[str] = set()
    for item in raw_items:
        proposal = _one_proposal(item)
        if proposal.name in names:
            msg = f"duplicate quantity {proposal.name}"
            raise ValueError(msg)
        names.add(proposal.name)
        proposals.append(proposal)
    return proposals


async def check_proposal(proposal: Proposal, bridge: Bridge, clock: Clock, task: TaskMessage) -> Verdict:
    units = normalise_units(proposal.units)
    script_units = normalise_units(proposal.script_units)
    try:
        if not same_dimension(units, script_units):
            note = f"symbolic units {units} against numerical units {script_units}"
            return _rejected(proposal, Status.UNIT_MISMATCH, note, units)
        symbolic = magnitude_in(proposal.expression, proposal.bindings, units)
    except UnitMismatchError:
        note = f"the expression is not the same dimension as {units}"
        return _rejected(proposal, Status.UNIT_MISMATCH, note, units)
    except ValueError as exc:
        return _rejected(proposal, Status.FAILED, str(exc), units)

    try:
        printed = await _run_script(proposal, bridge, clock, task)
        numerical = convert_magnitude(printed, script_units, units)
    except TimeoutError:
        return _rejected(proposal, Status.FAILED, "not enough time left to run the numerical script", units)
    except ValueError as exc:
        return _rejected(proposal, Status.FAILED, str(exc), units)

    return _compare(proposal, symbolic, numerical, units)


def feedback_for(verdicts: list[Verdict]) -> str | None:
    pending = [verdict for verdict in verdicts if not verdict.admitted]
    if not pending:
        return None
    lines = ["The cross-check rejected one or more quantities. Send the full JSON again."]
    lines.extend(verdict.model_note for verdict in pending)
    return "\n".join(lines)


async def _rounds(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> tuple[list[Verdict], bool]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": task.instruction},
    ]
    verdicts: list[Verdict] = []
    seen: set[str] = set()
    stopped = False
    for _ in range(MAX_MODEL_CALLS):
        if _out_of_time(clock):
            return verdicts, True
        reply = await model.complete(messages)
        await bridge.usage(reply.model, reply.input_tokens, reply.output_tokens, reply.cache_read_tokens)
        messages.append({"role": "assistant", "content": reply.content or ""})
        try:
            proposals = parse_proposals(reply.content or "")
        except ValueError as exc:
            note = f"Could not read quantities. {exc}. Reply with one JSON object."
            if note in seen:
                return verdicts, stopped
            seen.add(note)
            messages.append({"role": "user", "content": note})
            continue
        verdicts = []
        for proposal in proposals:
            if _out_of_time(clock):
                stopped = True
                break
            verdict = await check_proposal(proposal, bridge, clock, task)
            verdicts.append(verdict)
            await bridge.log(_log_line(verdict))
        if stopped:
            return verdicts, True
        note = feedback_for(verdicts)
        if note is None or note in seen:
            return verdicts, False
        seen.add(note)
        messages.append({"role": "user", "content": note})
    return verdicts, stopped


def _compare(proposal: Proposal, symbolic: float, numerical: float, units: str) -> Verdict:
    limit = max(proposal.tolerance_abs, proposal.tolerance_rel * max(abs(symbolic), abs(numerical)))
    record = (
        f"symbolic {_fmt(symbolic)} {units}, numerical {_fmt(numerical)} {units}, "
        f"tolerance_rel {_fmt(proposal.tolerance_rel)}, tolerance_abs {_fmt(proposal.tolerance_abs)}"
    )
    if abs(symbolic - numerical) <= limit:
        return Verdict(
            proposal.name,
            Status.AGREED,
            symbolic,
            numerical,
            units,
            proposal.tolerance_rel,
            proposal.tolerance_abs,
            proposal.explanation,
            record,
            "",
        )
    if proposal.explanation:
        return Verdict(
            proposal.name,
            Status.EXPLAINED,
            symbolic,
            numerical,
            units,
            proposal.tolerance_rel,
            proposal.tolerance_abs,
            proposal.explanation,
            record,
            "",
        )
    note = (
        f"Conflict on {proposal.name}: symbolic {_fmt(symbolic)} {units} and "
        f"numerical {_fmt(numerical)} {units} differ by more than "
        f"tolerance_rel {_fmt(proposal.tolerance_rel)} and tolerance_abs {_fmt(proposal.tolerance_abs)}. "
        "Change the expression or the script so both paths agree, or explain the disagreement in writing."
    )
    reason = "symbolic and numerical values differ by more than the tolerance, and no explanation was given"
    return Verdict(
        proposal.name,
        Status.CONFLICT,
        symbolic,
        numerical,
        units,
        proposal.tolerance_rel,
        proposal.tolerance_abs,
        "",
        reason,
        note,
    )


def _rejected(proposal: Proposal, status: Status, reason: str, units: str) -> Verdict:
    if status is Status.UNIT_MISMATCH:
        note = f"Unit mismatch on {proposal.name}: {reason}. The number was not written."
        # Magnitudes stay unset so a rejected unit pair cannot be rendered.
        return Verdict(
            proposal.name, status, None, None, units, proposal.tolerance_rel, proposal.tolerance_abs, "", reason, note
        )
    note = f"Check failed on {proposal.name}: {reason}"
    return Verdict(
        proposal.name, status, None, None, units, proposal.tolerance_rel, proposal.tolerance_abs, "", reason, note
    )


def _log_line(verdict: Verdict) -> str:
    if verdict.symbolic is None or verdict.numerical is None:
        return f"{verdict.name} {verdict.status.value}: {verdict.reason}"
    return (
        f"{verdict.name} {verdict.status.value}: symbolic {_fmt(verdict.symbolic)} "
        f"numerical {_fmt(verdict.numerical)} tolerance_rel {_fmt(verdict.tolerance_rel)} "
        f"tolerance_abs {_fmt(verdict.tolerance_abs)}"
    )


async def _run_script(proposal: Proposal, bridge: Bridge, clock: Clock, task: TaskMessage) -> float:
    timeout = _exec_budget(clock, task)
    if timeout is None:
        raise TimeoutError
    script = proposal.script.encode()
    if len(script) > _SCRIPT_BYTES or b"\x00" in script:
        msg = "numerical script is empty or too long"
        raise ValueError(msg)
    path = f".dual_check/{proposal.name}.py"
    if not await bridge.write_file(path, script):
        msg = "could not write the numerical script"
        raise ValueError(msg)
    quoted = shlex.quote(path)
    try:
        result = await bridge.exec(f"python3 {quoted}", timeout_sec=timeout)
    finally:
        await bridge.exec(f"rm -f -- {quoted}", timeout_sec=timeout)
    if result.timed_out:
        msg = "numerical script timed out"
        raise ValueError(msg)
    if result.exit_code != 0:
        msg = "numerical script failed"
        raise ValueError(msg)
    return _printed_number(result.output)


def _printed_number(output: str) -> float:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines or not _PRINTED_NUMBER.fullmatch(lines[-1]):
        msg = "numerical script must print a single number"
        raise ValueError(msg)
    value = float(lines[-1])
    if not math.isfinite(value):
        msg = "numerical script printed a non-finite number"
        raise ValueError(msg)
    return value


def _exec_budget(clock: Clock, task: TaskMessage) -> int | None:
    cap = min(_EXEC_CAP_SEC, task.limits.exec_timeout_sec)
    left = clock.remaining()
    if left is None:
        return cap
    usable = int(left - STOP_MARGIN_SEC)
    if usable < 1:
        return None
    return min(cap, usable)


def _out_of_time(clock: Clock) -> bool:
    left = clock.remaining()
    return left is not None and left < STOP_MARGIN_SEC


def _one_proposal(item: object) -> Proposal:
    if not isinstance(item, dict):
        msg = "each quantity must be an object"
        raise ValueError(msg)
    name = _text(item, "name")
    if not _QUANTITY_NAME.fullmatch(name):
        msg = f"quantity name {name} is not allowed"
        raise ValueError(msg)
    script = _text(item, "script")
    if not script.strip():
        msg = "script must be a non-empty string"
        raise ValueError(msg)
    return Proposal(
        name=name,
        expression=_text(item, "expression"),
        bindings=_bindings(item.get("bindings", {})),
        units=_text(item, "units"),
        script=script,
        script_units=_text(item, "script_units"),
        tolerance_rel=_tolerance(item.get("tolerance_rel", 1e-6)),
        tolerance_abs=_tolerance(item.get("tolerance_abs", 1e-9)),
        explanation=_optional_text(item.get("explanation", "")),
    )


def _bindings(raw: object) -> tuple[tuple[str, str], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        msg = "bindings must be an object"
        raise ValueError(msg)
    pairs: list[tuple[str, str]] = []
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            msg = "bindings must map names to expression strings"
            raise ValueError(msg)
        pairs.append((key, value))
    return tuple(pairs)


def _text(item: dict[str, Any], key: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        msg = f"{key} must be a non-empty string"
        raise ValueError(msg)
    return value.strip()


def _optional_text(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        msg = "explanation must be a string"
        raise ValueError(msg)
    return value.strip()[:2000]


def _tolerance(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = "tolerance must be a non-negative number"
        raise ValueError(msg)
    number = float(value)
    if not math.isfinite(number) or number < 0:
        msg = "tolerance must be a non-negative number"
        raise ValueError(msg)
    return number


def _json_object(text: str) -> dict[str, Any]:
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    raw = fenced.group(1) if fenced else text
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        msg = "no JSON object in the model reply"
        raise ValueError(msg)
    try:
        payload = json.loads(raw[start : end + 1])
    except json.JSONDecodeError as exc:
        msg = "the model reply is not valid JSON"
        raise ValueError(msg) from exc
    if not isinstance(payload, dict):
        msg = "the model reply must be a JSON object"
        raise ValueError(msg)
    return payload


def _draft(path: str) -> str:
    if path.endswith(".json"):
        return json.dumps({"status": "draft", "quantities": []}, indent=2) + "\n"
    if path.endswith(".csv"):
        return "name,status,symbolic,numerical,units,tolerance_rel,tolerance_abs,figure,explanation\n"
    return _DRAFT


def _render(path: str, verdicts: list[Verdict]) -> str:
    if not verdicts:
        return _draft(path)
    if path.endswith(".json"):
        return _render_json(verdicts)
    if path.endswith(".csv"):
        return _render_csv(verdicts)
    return _render_text(verdicts)


def _render_text(verdicts: list[Verdict]) -> str:
    lines = ["# Calculation", ""]
    for verdict in verdicts:
        lines.append(f"## {verdict.name}")
        lines.append(f"- status: {verdict.status.value}")
        if _show_numbers(verdict):
            lines.extend(_number_lines(verdict))
        else:
            lines.append(f"- reason: {verdict.reason}")
        lines.append("")
    return "\n".join(lines)


def _number_lines(verdict: Verdict) -> list[str]:
    symbolic, numerical = _magnitudes(verdict)
    lines = [
        f"- symbolic: {_fmt(symbolic)} {verdict.units}",
        f"- numerical: {_fmt(numerical)} {verdict.units}",
        f"- tolerance_rel: {_fmt(verdict.tolerance_rel)}",
        f"- tolerance_abs: {_fmt(verdict.tolerance_abs)}",
    ]
    if verdict.explanation:
        lines.append(f"- explanation: {verdict.explanation}")
    if verdict.admitted:
        lines.append(f"- figure: {_fmt(symbolic)} {verdict.units}")
    return lines


def _magnitudes(verdict: Verdict) -> tuple[float, float]:
    if verdict.symbolic is None or verdict.numerical is None:
        msg = "a rejected quantity has no magnitudes"
        raise RuntimeError(msg)
    return verdict.symbolic, verdict.numerical


def _show_numbers(verdict: Verdict) -> bool:
    # A unit mismatch has no magnitude to show. A conflict records both values
    # and the tolerance, and still has no figure line.
    return verdict.symbolic is not None and verdict.numerical is not None and verdict.status is not Status.UNIT_MISMATCH


def _render_json(verdicts: list[Verdict]) -> str:
    rows = []
    for verdict in verdicts:
        row: dict[str, object] = {"name": verdict.name, "status": verdict.status.value}
        if _show_numbers(verdict):
            row.update(_number_fields(verdict))
        else:
            row["reason"] = verdict.reason
        rows.append(row)
    return json.dumps({"status": "checked", "quantities": rows}, indent=2) + "\n"


def _number_fields(verdict: Verdict) -> dict[str, object]:
    symbolic, numerical = _magnitudes(verdict)
    fields: dict[str, object] = {
        "symbolic": symbolic,
        "numerical": numerical,
        "units": verdict.units,
        "tolerance_rel": verdict.tolerance_rel,
        "tolerance_abs": verdict.tolerance_abs,
    }
    if verdict.explanation:
        fields["explanation"] = verdict.explanation
    if verdict.admitted:
        fields["figure"] = verdict.symbolic
    return fields


def _render_csv(verdicts: list[Verdict]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        ["name", "status", "symbolic", "numerical", "units", "tolerance_rel", "tolerance_abs", "figure", "explanation"]
    )
    for verdict in verdicts:
        if _show_numbers(verdict):
            symbolic, numerical = _magnitudes(verdict)
            figure = _fmt(symbolic) if verdict.admitted else ""
            writer.writerow(
                [
                    verdict.name,
                    verdict.status.value,
                    _fmt(symbolic),
                    _fmt(numerical),
                    verdict.units,
                    _fmt(verdict.tolerance_rel),
                    _fmt(verdict.tolerance_abs),
                    figure,
                    verdict.explanation,
                ]
            )
        else:
            writer.writerow([verdict.name, verdict.status.value, "", "", "", "", "", "", verdict.reason])
    return buffer.getvalue()


def _final_message(paths: list[str], verdicts: list[Verdict], *, stopped: bool) -> str:
    parts = [f"dual_check wrote {', '.join(paths)}."]
    if stopped:
        parts.append(f"Stopped with under {int(STOP_MARGIN_SEC)} seconds left.")
    if not verdicts:
        parts.append("No quantity passed the cross-check.")
    for verdict in verdicts:
        if verdict.admitted and verdict.symbolic is not None and verdict.numerical is not None:
            parts.append(
                f"{verdict.name} {verdict.status.value}: figure {_fmt(verdict.symbolic)} {verdict.units} "
                f"(symbolic {_fmt(verdict.symbolic)}, numerical {_fmt(verdict.numerical)}, "
                f"tolerance_rel {_fmt(verdict.tolerance_rel)}, tolerance_abs {_fmt(verdict.tolerance_abs)})."
            )
        elif verdict.status is Status.CONFLICT and verdict.symbolic is not None and verdict.numerical is not None:
            parts.append(
                f"{verdict.name} conflict: symbolic {_fmt(verdict.symbolic)} {verdict.units}, "
                f"numerical {_fmt(verdict.numerical)} {verdict.units}, "
                f"tolerance_rel {_fmt(verdict.tolerance_rel)}, tolerance_abs {_fmt(verdict.tolerance_abs)}. "
                "No figure was written."
            )
        else:
            parts.append(f"{verdict.name} {verdict.status.value}: {verdict.reason}. No figure was written.")
    return " ".join(parts)


def _fmt(value: float) -> str:
    return format(value, ".12g")


async def _write(bridge: Bridge, paths: list[str], bodies: dict[str, str]) -> bool:
    wrote = False
    for path in paths:
        wrote = await bridge.write_file(path, bodies[path].encode()) or wrote
    return wrote
