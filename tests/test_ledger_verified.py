from __future__ import annotations

import asyncio
import base64
import io
import json
import re
import threading
import time
import zipfile
import zlib
from collections.abc import Sequence
from pathlib import Path

import pytest
import xlsxwriter
from docx import Document
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from pptx import Presentation
from pptx.util import Inches

from ple_arena.harnesses.ledger_verified import HARNESS
from ple_arena.harnesses.ledger_verified.harness import (
    _WHEEL_CAP,
    MODEL_TURN_CAP,
    LedgerVerifiedHarness,
    catalogue_bytes,
)
from ple_arena.harnesses.ledger_verified.verify import deliverable_text, parse_obligations
from ple_arena.interface import (
    ExecResult,
    Harness,
    HttpResult,
    Limits,
    McpServer,
    ModelReply,
    Outcome,
    TaskMessage,
    ToolCall,
)
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel

PATH = "/app/out/design.md"
INSTRUCTION = """\
deliverable: /app/out/design.md
unit: stress MPa
residual: required
code: phiMn 0 1
"""


def test_harness_importable() -> None:
    assert HARNESS.name == "ledger_verified"
    assert isinstance(HARNESS, Harness)


def proof(
    *,
    objective: str = "0.50",
    stress: str = "stress=250 MPa",
    equation: str | None = "equation: 100/400 - 1/4",
    code: str = "0.90",
    note: str = "ok",
) -> str:
    lines = [stress, "phiMn,note", f"{code},{note}", f"objective: {objective}"]
    if equation is not None:
        lines.insert(1, equation)
    return "\n".join(lines) + "\n"


def _reply(
    content: str | None,
    path: str = PATH,
    *,
    finish: bool = False,
    inp: int = 10,
    out: int = 4,
    cache: int = 0,
    extra: tuple[ToolCall, ...] = (),
) -> ModelReply:
    calls: list[ToolCall] = []
    if content is not None:
        calls.append(ToolCall("w", "write_file", json.dumps({"path": path, "content": content})))
    calls.extend(extra)
    if finish:
        calls.append(ToolCall("f", "finish", "{}"))
    return ModelReply(None, tuple(calls), inp, out, cache, "scripted")


def _spare() -> ModelReply:
    return ModelReply("unused", (), 99, 99, 0, "scripted")


def _run(
    tmp_path: Path,
    instruction: str,
    replies: Sequence[ModelReply],
    *,
    budget: float | None = 21600,
    wheels: Path | None = None,
    mcp: bool = False,
    limits: Limits | None = None,
    clock: FakeClock | None = None,
) -> tuple[Outcome, LocalBridge, ScriptedModel]:
    servers = (McpServer("docs", "http://127.0.0.1:9/mcp"),) if mcp else ()
    task = TaskMessage(instruction=instruction, mcp_servers=servers, limits=limits or Limits())
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel(list(replies))
    harness = HARNESS if wheels is None else LedgerVerifiedHarness(wheel_source=wheels)
    used = clock if clock is not None else FakeClock(budget)
    outcome = asyncio.run(harness.run(task, bridge, model, used))
    return outcome, bridge, model


def _cost(logs: list[str]) -> dict[str, str]:
    lines = [line for line in logs if line.startswith("cost ")]
    assert len(lines) == 1
    return dict(part.split("=", 1) for part in lines[0].split()[1:])


def _ooxml(kind: str, body: str) -> bytes:
    spec = {
        "xlsx": (
            "xl/workbook.xml",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
            "xl/worksheets/sheet1.xml",
        ),
        "docx": (
            "word/document.xml",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
            "word/document.xml",
        ),
        "pptx": (
            "ppt/presentation.xml",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
            "ppt/slides/slide1.xml",
        ),
    }
    part, ctype, visible = spec[kind]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as package:
        package.writestr("[Content_Types].xml", f'<Types><Override PartName="/{part}" ContentType="{ctype}"/></Types>')
        package.writestr(part, body if part == visible else "<workbook/>")
        if part != visible:
            package.writestr(visible, body)
    return buf.getvalue()


def _broken_deflate() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as package:
        package.writestr("a.txt", b"hello hello hello hello hello")
    blob = bytearray(buf.getvalue())
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        info = package.infolist()[0]
        start = info.header_offset + 30 + len(info.filename) + len(info.extra)
    blob[start + 1] ^= 0x5A
    return bytes(blob)


def _flagged_encrypted(data: bytes) -> bytes:
    blob = bytearray(data)
    blob[6] |= 0x01
    central = blob.find(b"PK\x01\x02")
    blob[central + 8] |= 0x01
    return bytes(blob)


def _binary_reply(path: str, encoded: str) -> ModelReply:
    return ModelReply(
        None,
        (
            ToolCall("w", "write_file", json.dumps({"path": path, "content_base64": encoded})),
            ToolCall("f", "finish", "{}"),
        ),
        8,
        3,
        0,
        "scripted",
    )


def _pdf(payload: bytes) -> bytes:
    stream = zlib.compress(payload)
    raw = (
        b"%PDF-1.4\n1 0 obj\n<< /Filter /FlateDecode /Length "
        + str(len(stream)).encode("ascii")
        + b" >>\nstream\n"
        + stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    if len(raw) < 64:
        raw += b"%" + (b" " * (64 - len(raw)))
    return raw


def _ifc(body: str) -> str:
    text = "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n" + body + "\nENDSEC;\nEND-ISO-10303-21;\n"
    if len(text.encode()) < 64:
        text += " " * (64 - len(text.encode()))
    return text


def test_matching_unit_seals_on_one_turn(tmp_path: Path) -> None:
    outcome, bridge, model = _run(
        tmp_path, INSTRUCTION, [_reply(proof(stress="stress=1 Pa"), finish=True, inp=11, out=7)]
    )
    assert len(model.calls) == 1
    assert outcome.error is None
    assert bridge.usage_records == [("scripted", 11, 7, 0)]
    assert "stress=1 Pa" in (tmp_path / "out" / "design.md").read_text()
    assert "sealed objective=0.5" in "\n".join(bridge.logs)


@pytest.mark.parametrize(
    ("stress", "detail"),
    [
        ("stress=10 kN", "stress declared kN, instruction requires MPa"),
        ("stress=10 psi", "stress declared psi, instruction requires MPa"),
    ],
)
def test_unit_mismatch_is_returned_and_retried_within_the_cap(tmp_path: Path, stress: str, detail: str) -> None:
    bad = _reply(proof(stress=stress), finish=True, inp=11, out=7)
    outcome, bridge, model = _run(tmp_path, INSTRUCTION, [bad] * MODEL_TURN_CAP + [_spare()])
    text = (tmp_path / "out" / "design.md").read_text()
    assert len(model.calls) == MODEL_TURN_CAP
    assert outcome.error == "gate failed; refused done"
    assert bridge.usage_records == [("scripted", 11, 7, 0)] * MODEL_TURN_CAP
    assert f"correction check=units path={PATH} detail={detail}" in model.calls[1][1]["content"]
    assert detail in outcome.final_message
    assert "check=residual" not in outcome.final_message
    assert "check=code_column" not in outcome.final_message
    assert stress not in text


@pytest.mark.parametrize(
    ("content", "check", "detail"),
    [
        (proof(equation="equation: 1 - 2"), "residual", "equation residual failed: 1 - 2"),
        (proof(equation=None), "residual", "equation missing"),
        (proof(code="1.5"), "code_column", "phiMn=1.5 outside [0, 1]"),
        (proof(objective="0"), "objective", "objective is not positive: 0"),
        (proof(objective="-1"), "objective", "objective is not positive: -1"),
    ],
)
def test_failed_check_is_returned_until_the_cap(tmp_path: Path, content: str, check: str, detail: str) -> None:
    bad = _reply(content, finish=True)
    outcome, _bridge, model = _run(tmp_path, INSTRUCTION, [bad] * MODEL_TURN_CAP + [_spare()])
    assert len(model.calls) == MODEL_TURN_CAP
    assert outcome.error == "gate failed; refused done"
    assert f"correction check={check} path={PATH} detail={detail}" in model.calls[1][1]["content"]
    assert detail in outcome.final_message
    assert (tmp_path / "out" / "design.md").read_text() == "# draft\n"


def test_failed_check_returns_a_correction_and_the_model_retries(tmp_path: Path) -> None:
    bad = _reply(proof(equation="equation: 1 - 2"), finish=True, inp=11, out=7)
    good = _reply(proof(), finish=True, inp=5, out=2)
    outcome, _bridge, model = _run(tmp_path, INSTRUCTION, [bad, good, _spare()])
    user = model.calls[1][1]["content"]
    assert len(model.calls) == 2
    assert outcome.error is None
    assert "correction check=residual" in user
    assert "equation residual failed: 1 - 2" in user
    assert (tmp_path / "out" / "design.md").read_text() == proof()


@pytest.mark.parametrize(
    ("suffix", "content", "detail"),
    [
        (".pdf", "not a pdf", "pdf header missing"),
        (".xlsx", "not a zip", "xlsx package unreadable"),
        (".ifc", "not ifc", "ifc header missing"),
        (".json", "{", "json parse failed"),
        (".csv", "", "placeholder"),
    ],
)
def test_file_type_reject_is_returned_within_the_cap(tmp_path: Path, suffix: str, content: str, detail: str) -> None:
    path = f"/app/out/note{suffix}"
    bad = _reply(content, path, finish=True)
    outcome, _bridge, model = _run(
        tmp_path,
        f"deliverable: {path}\n",
        [bad] * MODEL_TURN_CAP + [_spare()],
    )
    assert len(model.calls) == MODEL_TURN_CAP
    assert outcome.error == "gate failed; refused done"
    assert f"correction check=file_type path={path} detail={detail}" in model.calls[1][1]["content"]
    assert detail in outcome.final_message


def test_same_turn_can_improve_only_a_strictly_higher_objective(tmp_path: Path) -> None:
    replies = [
        _reply(proof(objective="0.40", note="low"), inp=10, out=4),
        _reply(proof(objective="0.70", note="high"), inp=10, out=4),
        _reply(proof(objective="0.20", note="worse"), finish=True, inp=10, out=4),
        _spare(),
    ]
    outcome, bridge, model = _run(tmp_path, INSTRUCTION, replies)
    text = (tmp_path / "out" / "design.md").read_text()
    logs = "\n".join(bridge.logs)
    assert len(model.calls) == 3
    assert outcome.error is None
    assert "high" in text
    assert "objective: 0.70" in text
    assert "worse" not in text
    assert "sealed objective=0.4 seal_by=5400" in logs
    assert "checkpoint keep objective=0.7" in logs
    assert "checkpoint reject objective=0.2" in logs
    assert "sealed objective=0.4" in model.calls[1][1]["content"]
    assert "sealed objective=0.7" in model.calls[2][1]["content"]
    cost = _cost(bridge.logs)
    assert cost["model_turns"] == "3"
    assert cost["verifier_passes"] == "12"
    assert cost["verifier_per_turn"] == "4.000"
    assert cost["tool_bytes"] == str(catalogue_bytes() * 3)
    assert cost["input_tokens"] == "30"
    assert cost["output_tokens"] == "12"
    assert "check=units" not in model.calls[1][1]["content"]


def test_equal_objective_keeps_the_sealed_bytes(tmp_path: Path) -> None:
    replies = [
        _reply(proof(objective="0.40", note="kept")),
        _reply(proof(objective="0.40", note="dropped"), finish=True),
        _spare(),
    ]
    outcome, bridge, model = _run(tmp_path, INSTRUCTION, replies)
    text = (tmp_path / "out" / "design.md").read_text()
    assert len(model.calls) == 2
    assert outcome.error is None
    assert "kept" in text
    assert "dropped" not in text
    assert "checkpoint reject objective=0.4" in "\n".join(bridge.logs)


def test_turn_cap_leaves_the_extra_reply_unsent(tmp_path: Path) -> None:
    replies = [
        _reply(proof(objective=f"0.{index}0", note=f"n{index}"), inp=1, out=1) for index in range(1, MODEL_TURN_CAP + 2)
    ]
    outcome, _bridge, model = _run(tmp_path, INSTRUCTION, replies)
    text = (tmp_path / "out" / "design.md").read_text()
    assert len(model.calls) == MODEL_TURN_CAP
    assert outcome.error is None
    assert "n3" in text
    assert "objective: 0.30" in text
    assert "n4" not in text


def test_passing_draft_already_on_disk_seals_without_a_model_turn(tmp_path: Path) -> None:
    destination = tmp_path / "out"
    destination.mkdir()
    destination.joinpath("design.md").write_text(proof())
    outcome, bridge, model = _run(tmp_path, INSTRUCTION, [_spare()], budget=10)
    assert model.calls == []
    assert outcome.error is None
    assert "unused" not in (tmp_path / "out" / "design.md").read_text()
    cost = _cost(bridge.logs)
    assert cost["model_turns"] == "0"
    assert cost["verifier_passes"] == "4"
    assert cost["verifier_per_turn"] == "0.000"
    assert "sealed objective=0.5 seal_by=5400" in "\n".join(bridge.logs)


def test_low_clock_writes_a_file_and_does_not_call_the_model(tmp_path: Path) -> None:
    outcome, bridge, model = _run(tmp_path, "deliverable: /app/out/design.md\n", [_spare()], budget=10)
    assert model.calls == []
    assert outcome.error == "gate failed; refused done"
    assert (tmp_path / "out" / "design.md").read_text() == "# draft\n"
    assert "check=file_type" in outcome.final_message
    assert "placeholder" in outcome.final_message
    cost = _cost(bridge.logs)
    assert cost["model_turns"] == "0"
    assert cost["verifier_passes"] == "1"
    assert cost["verifier_per_turn"] == "0.000"
    assert cost["input_tokens"] == "0"
    assert cost["output_tokens"] == "0"


def test_cost_line_forwards_declared_tokens_and_catalogue_bytes(tmp_path: Path) -> None:
    outcome, bridge, model = _run(
        tmp_path,
        INSTRUCTION,
        [_reply(proof(), finish=True, inp=11, out=7, cache=3)],
        mcp=True,
    )
    assert len(model.calls) == 1
    assert outcome.error is None
    assert bridge.usage_records == [("scripted", 11, 7, 3)]
    cost = _cost(bridge.logs)
    assert cost["model_turns"] == "1"
    assert cost["model_turn_cap"] == str(MODEL_TURN_CAP)
    assert cost["verifier_passes"] == "4"
    assert cost["verifier_per_turn"] == "4.000"
    assert cost["tool_bytes"] == str(catalogue_bytes())
    assert cost["input_tokens"] == "11"
    assert cost["output_tokens"] == "7"
    assert outcome.final_message.endswith(next(line for line in bridge.logs if line.startswith("cost ")))


def test_exec_bytes_are_forwarded_only_on_the_next_turn_and_capped(tmp_path: Path) -> None:
    command = "printf '%s' '" + ("x" * 20000) + "'"
    first = ModelReply(
        None,
        (
            ToolCall("e", "exec", json.dumps({"command": command})),
            ToolCall("w", "write_file", json.dumps({"path": PATH, "content": proof(objective="0.40", note="one")})),
        ),
        5,
        5,
        0,
        "scripted",
    )
    second = _reply(proof(objective="0.60", note="two"), finish=True, inp=6, out=2)
    outcome, bridge, model = _run(tmp_path, INSTRUCTION, [first, second, _spare()])
    user = model.calls[1][1]["content"]
    extra = int(_cost(bridge.logs)["tool_bytes"]) - catalogue_bytes() * 2
    assert len(model.calls) == 2
    assert outcome.error is None
    assert "two" in (tmp_path / "out" / "design.md").read_text()
    assert "exec_exit=0" in user
    assert "x" * 9000 not in user
    assert 0 < extra <= 8001


def test_backtick_path_is_the_deliverable(tmp_path: Path) -> None:
    instruction = "Write `/app/out/design.md` now\nunit: stress MPa\nresidual: required\ncode: phiMn 0 1\n"
    outcome, _bridge, model = _run(tmp_path, instruction, [_reply(proof(), finish=True)])
    assert len(model.calls) == 1
    assert outcome.error is None
    assert (tmp_path / "out" / "design.md").read_text() == proof()


def test_xlsx_package_parses_and_seals(tmp_path: Path) -> None:
    encoded = base64.b64encode(_ooxml("xlsx", "\nobjective: 0.50\n")).decode("ascii")
    reply = _binary_reply("/app/out/book.xlsx", encoded)
    outcome, bridge, model = _run(tmp_path, "deliverable: /app/out/book.xlsx\n", [reply, _spare()])
    assert len(model.calls) == 1
    assert outcome.error is None
    assert "sealed objective=0.5" in "\n".join(bridge.logs)
    assert (tmp_path / "out" / "book.xlsx").read_bytes().startswith(b"PK")


def test_staging_twice_leaves_the_same_bytes(tmp_path: Path) -> None:
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    blob = b"proof-wheel-v1"
    (wheels / "proof.whl").write_bytes(blob)
    work = tmp_path / "work"
    work.mkdir()
    instruction = "deliverable: /app/out/design.md\n"
    body = "objective: 0.40\n"
    harness_runs: list[Outcome] = []
    task = TaskMessage(instruction=instruction)
    bridge = LocalBridge(work, task)
    harness = LedgerVerifiedHarness(wheel_source=wheels)
    for _ in range(2):
        model = ScriptedModel([_reply(body, finish=True, inp=3, out=2)])
        harness_runs.append(asyncio.run(harness.run(task, bridge, model, FakeClock())))
    assert [item.error for item in harness_runs] == [None, None]
    assert (work / "tmp" / ".wheels" / "proof.whl").read_bytes() == blob
    assert (work / "out" / "design.md").read_text() == body


def test_late_seal_is_marked_and_an_untimed_task_has_no_deadline(tmp_path: Path) -> None:
    class _Elapsed(FakeClock):
        def elapsed(self) -> float:
            return 6000.0

    late, late_bridge, _late_model = _run(tmp_path, INSTRUCTION, [_reply(proof(), finish=True)], clock=_Elapsed())
    assert late.error is None
    assert "seal_by=5400 elapsed=6000 late" in "\n".join(late_bridge.logs)

    other = tmp_path / "untimed"
    other.mkdir()
    outcome, bridge, _model = _run(
        other,
        "deliverable: /app/out/design.md\n",
        [_reply("objective: 0.20\n", finish=True)],
        limits=Limits(agent_timeout_sec=None),
    )
    assert outcome.error is None
    assert "seal_by=untimed" in "\n".join(bridge.logs)


def test_failed_restore_surfaces_an_error(tmp_path: Path) -> None:
    class _Bridge(LocalBridge):
        def __init__(self, workdir: Path, task: TaskMessage) -> None:
            super().__init__(workdir, task)
            self.writes = 0

        async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
            self.writes += 1
            if self.writes >= 3:
                return False
            return await super().write_file(path, content, append=append)

    task = TaskMessage(instruction=INSTRUCTION)
    bridge = _Bridge(tmp_path, task)
    bad = _reply(proof(equation="equation: 1 - 2"), finish=True)
    outcome = asyncio.run(HARNESS.run(task, bridge, ScriptedModel([bad, _spare()]), FakeClock()))
    assert outcome.error == "restore failed; refused done"
    assert "restore failed" in outcome.final_message


def test_restore_that_raises_returns_an_outcome(tmp_path: Path) -> None:
    class _Bridge(LocalBridge):
        def __init__(self, workdir: Path, task: TaskMessage) -> None:
            super().__init__(workdir, task)
            self.writes = 0

        async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
            self.writes += 1
            if self.writes >= 3:
                msg = "disk"
                raise RuntimeError(msg)
            return await super().write_file(path, content, append=append)

    task = TaskMessage(instruction=INSTRUCTION)
    bridge = _Bridge(tmp_path, task)
    bad = _reply(proof(equation="equation: 1 - 2"), finish=True)
    outcome = asyncio.run(HARNESS.run(task, bridge, ScriptedModel([bad, _spare()]), FakeClock()))
    assert outcome.error == "restore failed; refused done"


@pytest.mark.parametrize(
    ("suffix", "content", "detail"),
    [
        (".pdf", "%PDF-1.4\nobjective: 0.5\n", "pdf structure missing"),
        (".ifc", "ISO-10303-21;\nobjective: 0.5\n", "ifc structure missing"),
        (".md", "# draft\n", "placeholder"),
    ],
)
def test_placeholder_and_header_only_files_are_rejected(tmp_path: Path, suffix: str, content: str, detail: str) -> None:
    path = f"/app/out/note{suffix}"
    bad = _reply(content, path, finish=True)
    outcome, _bridge, model = _run(tmp_path, f"deliverable: {path}\n", [bad] * MODEL_TURN_CAP + [_spare()])
    assert len(model.calls) == MODEL_TURN_CAP
    assert outcome.error == "gate failed; refused done"
    assert detail in outcome.final_message


def test_plain_zip_and_corrupt_zip_do_not_seal(tmp_path: Path) -> None:
    plain = io.BytesIO()
    with zipfile.ZipFile(plain, "w") as package:
        package.writestr("note.txt", "objective: 0.50\n")
    encoded = base64.b64encode(plain.getvalue()).decode("ascii")
    reply = _binary_reply("/app/out/book.xlsx", encoded)
    outcome, _bridge, model = _run(tmp_path, "deliverable: /app/out/book.xlsx\n", [reply] * MODEL_TURN_CAP + [_spare()])
    assert len(model.calls) == MODEL_TURN_CAP
    assert outcome.error == "gate failed; refused done"
    assert "xlsx content type missing" in outcome.final_message

    for index, blob in enumerate((_broken_deflate(), _flagged_encrypted(plain.getvalue()))):
        work = tmp_path / f"bad-{index}"
        work.mkdir()
        poisoned = _binary_reply("/app/out/book.xlsx", base64.b64encode(blob).decode("ascii"))
        crashed, _bridge, calls = _run(
            work, "deliverable: /app/out/book.xlsx\n", [poisoned] * MODEL_TURN_CAP + [_spare()]
        )
        assert crashed.error == "gate failed; refused done"
        assert "xlsx package unreadable" in calls.calls[1][1]["content"]


def test_nan_bounds_and_nan_code_are_rejected(tmp_path: Path) -> None:
    nan_cell = _reply(proof(code="nan"), finish=True)
    cell, _bridge, cell_model = _run(tmp_path, INSTRUCTION, [nan_cell] * MODEL_TURN_CAP + [_spare()])
    assert cell.error == "gate failed; refused done"
    assert "phiMn is not finite" in cell_model.calls[1][1]["content"]

    other = tmp_path / "bounds"
    other.mkdir()
    instruction = "deliverable: /app/out/design.md\ncode: phiMn nan 1\n"
    bounded = _reply("phiMn,note\n0.90,ok\nobjective: 0.40\n", finish=True)
    outcome, _bridge, model = _run(other, instruction, [bounded] * MODEL_TURN_CAP + [_spare()])
    assert outcome.error == "gate failed; refused done"
    assert "bounds are not finite" in model.calls[1][1]["content"]


def test_vacuous_zero_and_last_unit_token_are_rejected(tmp_path: Path) -> None:
    vacuous = _reply(proof(equation="equation: 0"), finish=True)
    outcome, _bridge, model = _run(tmp_path, INSTRUCTION, [vacuous] * MODEL_TURN_CAP + [_spare()])
    assert outcome.error == "gate failed; refused done"
    assert "equation residual is vacuous: 0" in model.calls[1][1]["content"]

    other = tmp_path / "units"
    other.mkdir()
    body = "stress=10 kN\nstress=250 MPa\n" + proof()
    last = _reply(body, finish=True)
    rejected, _bridge, calls = _run(other, INSTRUCTION, [last] * MODEL_TURN_CAP + [_spare()])
    assert rejected.error == "gate failed; refused done"
    assert "stress declared kN, instruction requires MPa" in calls.calls[1][1]["content"]


def test_objective_comes_from_the_deliverable_not_the_instruction(tmp_path: Path) -> None:
    instruction = INSTRUCTION + "objective: 9.99\n"
    outcome, bridge, model = _run(tmp_path, instruction, [_reply(proof(objective="0.40"), finish=True)])
    logs = "\n".join(bridge.logs)
    assert len(model.calls) == 1
    assert outcome.error is None
    assert "sealed objective=0.4" in logs
    assert "9.99" not in logs
    assert "Best objective: 0.4." in outcome.final_message


def test_a_sibling_file_cannot_overwrite_the_deliverable_objective(tmp_path: Path) -> None:
    instruction = "deliverable: /app/out/design.md\ndeliverable: /app/out/note.md\n" + INSTRUCTION.split("\n", 1)[1]
    note = ToolCall("n", "write_file", json.dumps({"path": "/app/out/note.md", "content": "objective: 9.99\n"}))
    outcome, bridge, model = _run(tmp_path, instruction, [_reply(proof(objective="0.40"), finish=True, extra=(note,))])
    logs = "\n".join(bridge.logs)
    assert len(model.calls) == 1
    assert outcome.error is None
    assert "sealed objective=0.4" in logs
    assert "9.99" not in logs


def test_input_prose_does_not_seal_a_placeholder(tmp_path: Path) -> None:
    instruction = "deliverable: /app/out/a.md\ndeliverable: /app/out/b.md\nobjective: 9.99\n"
    note = ToolCall("n", "write_file", json.dumps({"path": "/app/out/b.md", "content": "note objective: 0.8\n"}))
    bad = _reply("# draft\n", "/app/out/a.md", finish=True, extra=(note,))
    outcome, _bridge, model = _run(tmp_path, instruction, [bad] * MODEL_TURN_CAP + [_spare()])
    assert len(model.calls) == MODEL_TURN_CAP
    assert outcome.error == "gate failed; refused done"
    assert "Best objective: 0.8" not in outcome.final_message
    assert "9.99" not in outcome.final_message


def test_scientific_notation_and_small_powers_pass(tmp_path: Path) -> None:
    scientific, _bridge, model = _run(
        tmp_path, INSTRUCTION, [_reply(proof(equation="equation: 1e-3 - 0.001"), finish=True)]
    )
    assert len(model.calls) == 1
    assert scientific.error is None
    power_dir = tmp_path / "power"
    power_dir.mkdir()
    power, _bridge, _model = _run(power_dir, INSTRUCTION, [_reply(proof(equation="equation: 2**3 - 8"), finish=True)])
    assert power.error is None


def test_deflated_office_and_pdf_text_are_read(tmp_path: Path) -> None:
    hidden = _ooxml("xlsx", "\nobjective: 0\n")
    reply = _binary_reply("/app/out/book.xlsx", base64.b64encode(hidden).decode("ascii"))
    outcome, _bridge, model = _run(tmp_path, "deliverable: /app/out/book.xlsx\n", [reply] * MODEL_TURN_CAP + [_spare()])
    assert outcome.error == "gate failed; refused done"
    assert "objective is not positive: 0" in model.calls[1][1]["content"]

    slides = tmp_path / "slides"
    slides.mkdir()
    pptx = _binary_reply("/app/out/deck.pptx", base64.b64encode(_ooxml("pptx", "\nobjective: 0.40\n")).decode("ascii"))
    sealed, bridge, pptx_model = _run(slides, "deliverable: /app/out/deck.pptx\n", [pptx, _spare()])
    assert len(pptx_model.calls) == 1
    assert sealed.error is None
    assert "sealed objective=0.4" in "\n".join(bridge.logs)

    document = tmp_path / "pdf"
    document.mkdir()
    pdf = _binary_reply("/app/out/note.pdf", base64.b64encode(_pdf(b"objective: 0.40\n")).decode("ascii"))
    read, pdf_bridge, pdf_model = _run(document, "deliverable: /app/out/note.pdf\n", [pdf, _spare()])
    assert len(pdf_model.calls) == 1
    assert read.error is None
    assert "sealed objective=0.4" in "\n".join(pdf_bridge.logs)


def test_real_ifc_seals_and_a_short_header_does_not(tmp_path: Path) -> None:
    body = _ifc("objective: 0.40")
    outcome, bridge, model = _run(
        tmp_path, "deliverable: /app/out/model.ifc\n", [_reply(body, "/app/out/model.ifc", finish=True)]
    )
    assert len(model.calls) == 1
    assert outcome.error is None
    assert "sealed objective=0.4" in "\n".join(bridge.logs)


def test_bad_bytes_return_an_outcome(tmp_path: Path) -> None:
    cases = [
        json.dumps({"path": PATH, "content": "\ud800"}),
        json.dumps({"path": "/app/out/a\u0000.md", "content": "hi"}),
        json.dumps({"path": PATH, "content_base64": "éé"}),
        json.dumps({"path": "/app", "content": "root"}),
    ]
    for index, raw in enumerate(cases):
        work = tmp_path / f"case-{index}"
        work.mkdir()
        reply = ModelReply(None, (ToolCall("w", "write_file", raw), ToolCall("f", "finish", "{}")), 1, 1, 0, "scripted")
        outcome, _bridge, _model = _run(work, INSTRUCTION, [reply] * MODEL_TURN_CAP + [_spare()])
        assert outcome.error == "gate failed; refused done"


def test_prose_path_and_a_missing_objective_tag_still_run(tmp_path: Path) -> None:
    instruction = (
        "Write the memo at /app/out/design.md before noon.\nunit: stress MPa\nresidual: required\ncode: phiMn 0 1\n"
    )
    outcome, _bridge, model = _run(tmp_path, instruction, [_reply(proof(), finish=True)])
    assert len(model.calls) == 1
    assert outcome.error is None
    assert (tmp_path / "out" / "design.md").read_text() == proof()

    other = tmp_path / "bare"
    other.mkdir()
    bare = "stress=250 MPa\nequation: 100/400 - 1/4\nphiMn,note\n0.90,ok\n"
    missing, bridge, _model = _run(other, INSTRUCTION, [_reply(bare, finish=True)])
    assert missing.error is None
    assert "sealed objective=none" in "\n".join(bridge.logs)


def test_wheels_skip_symlinks_and_oversize_and_chunk_the_rest(tmp_path: Path) -> None:
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    blob = b"abcdefghij" * 5
    (wheels / "proof.whl").write_bytes(blob)
    (wheels / "link.whl").symlink_to(wheels / "proof.whl")
    (wheels / "huge.whl").write_bytes(b"x" * (_WHEEL_CAP + 1))
    work = tmp_path / "work"
    work.mkdir()
    task = TaskMessage(
        instruction="deliverable: /app/out/design.md\n",
        limits=Limits(max_write_bytes=8),
    )
    bridge = LocalBridge(work, task)
    harness = LedgerVerifiedHarness(wheel_source=wheels)
    model = ScriptedModel([_reply("objective: 0.40\n", finish=True)])
    outcome = asyncio.run(harness.run(task, bridge, model, FakeClock()))
    staged = work / "tmp" / ".wheels"
    assert outcome.error is None
    assert (staged / "proof.whl").read_bytes() == blob
    assert not (staged / "link.whl").exists()
    assert not (staged / "huge.whl").exists()
    assert (work / "out" / "design.md").read_text() == "objective: 0.40\n"


@pytest.mark.parametrize("equation", ["todo", "x", "x - x", "F - m*a", "nan", "inf", "0*x", "1 - 2 + x"])
def test_free_symbols_and_placeholders_do_not_satisfy_a_residual(tmp_path: Path, equation: str) -> None:
    bad = _reply(proof(equation=f"equation: {equation}"), finish=True)
    outcome, _bridge, model = _run(tmp_path, INSTRUCTION, [bad] * MODEL_TURN_CAP + [_spare()])
    assert len(model.calls) == MODEL_TURN_CAP
    assert outcome.error == "gate failed; refused done"
    assert (
        f"correction check=residual path={PATH} detail=equation residual failed: {equation}"
        in model.calls[1][1]["content"]
    )


def test_huge_power_returns_a_correction_without_hanging(tmp_path: Path) -> None:
    bad = _reply(proof(equation="equation: 9**9**9"), finish=True)
    box: list[tuple[Outcome, LocalBridge, ScriptedModel]] = []

    def work() -> None:
        box.append(_run(tmp_path, INSTRUCTION, [bad] * MODEL_TURN_CAP + [_spare()]))

    started = time.perf_counter()
    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(2)
    assert not thread.is_alive()
    assert time.perf_counter() - started < 2
    outcome, _bridge, model = box[0]
    assert outcome.error == "gate failed; refused done"
    assert "correction check=residual" in model.calls[1][1]["content"]
    assert len(model.calls) == MODEL_TURN_CAP


def test_an_input_path_cannot_spoof_or_roll_back_the_deliverable(tmp_path: Path) -> None:
    instruction = (
        "Read `/app/in/notes.md` then write `/app/out/design.md`.\n"
        "unit: stress MPa\nresidual: required\ncode: phiMn 0 1\n"
    )
    note = ToolCall("n", "write_file", json.dumps({"path": "/app/in/notes.md", "content": "objective: 9.99\n"}))
    replies = [
        _reply(proof(objective="0.40"), finish=False, extra=(note,)),
        _reply(proof(objective="0.70"), finish=True),
        _spare(),
    ]
    outcome, bridge, model = _run(tmp_path, instruction, replies)
    text = (tmp_path / "out" / "design.md").read_text()
    logs = "\n".join(bridge.logs)
    assert len(model.calls) == 2
    assert outcome.error is None
    assert "0.70" in text
    assert "sealed objective=0.4" in logs
    assert "checkpoint keep objective=0.7" in logs
    assert "9.99" not in logs


def test_a_binary_input_path_does_not_block_the_deliverable(tmp_path: Path) -> None:
    instruction = "Read the scan at /app/in/scan.pdf and write the memo at /app/out/design.md.\n"
    outcome, bridge, model = _run(tmp_path, instruction, [_reply("objective: 0.40\n", finish=True)])
    assert len(model.calls) == 1
    assert outcome.error is None
    assert "sealed objective=0.4" in "\n".join(bridge.logs)
    assert not (tmp_path / "in" / "scan.pdf").exists()


def test_xml_tags_and_pdf_literals_are_part_of_the_check(tmp_path: Path) -> None:
    hidden = "<w:t>equation: 1 - 2</w:t><w:t>objective: 0.40</w:t>"
    docx = _binary_reply("/app/out/note.docx", base64.b64encode(_ooxml("docx", hidden)).decode("ascii"))
    outcome, _bridge, model = _run(tmp_path, "deliverable: /app/out/note.docx\n", [docx] * MODEL_TURN_CAP + [_spare()])
    assert outcome.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]

    shown = tmp_path / "tj"
    shown.mkdir()
    pdf = _binary_reply("/app/out/n.pdf", base64.b64encode(_pdf_tj()).decode("ascii"))
    tj, _bridge, tj_model = _run(shown, "deliverable: /app/out/n.pdf\n", [pdf] * MODEL_TURN_CAP + [_spare()])
    assert tj.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in tj_model.calls[1][1]["content"]

    indirect = tmp_path / "indirect"
    indirect.mkdir()
    nested = _binary_reply("/app/out/n.pdf", base64.b64encode(_pdf_indirect(b"objective: 0.40\n")).decode("ascii"))
    sealed, bridge, calls = _run(indirect, "deliverable: /app/out/n.pdf\n", [nested, _spare()])
    assert len(calls.calls) == 1
    assert sealed.error is None
    assert "sealed objective=0.4" in "\n".join(bridge.logs)


def test_scientific_units_match_the_whole_token(tmp_path: Path) -> None:
    good, _bridge, model = _run(tmp_path, INSTRUCTION, [_reply(proof(stress="stress=2.5e2 MPa"), finish=True)])
    assert len(model.calls) == 1
    assert good.error is None
    other = tmp_path / "kn"
    other.mkdir()
    bad = _reply(proof(stress="stress=2.5e2 kN"), finish=True)
    rejected, _bridge, calls = _run(other, INSTRUCTION, [bad] * MODEL_TURN_CAP + [_spare()])
    assert rejected.error == "gate failed; refused done"
    assert "stress declared kN, instruction requires MPa" in calls.calls[1][1]["content"]


def test_exec_nul_and_surrogate_keep_the_cost_log(tmp_path: Path) -> None:
    first = _reply(proof(objective="0.40"), finish=False)
    for index, command in enumerate(("echo ok\x00", "echo \ud800")):
        work = tmp_path / f"case-{index}"
        work.mkdir()
        second = ModelReply(
            None,
            (ToolCall("e", "exec", json.dumps({"command": command})), ToolCall("f", "finish", "{}")),
            1,
            1,
            0,
            "scripted",
        )
        outcome, bridge, model = _run(work, INSTRUCTION, [first, second, _spare()])
        assert len(model.calls) == 2
        assert outcome.error is None
        assert any(line.startswith("cost ") for line in bridge.logs)
        assert "objective: 0.40" in (work / "out" / "design.md").read_text()


def test_a_raising_exec_on_a_sealed_run_still_logs_cost(tmp_path: Path) -> None:
    class _Boom(LocalBridge):
        async def exec(self, command: str, timeout_sec: int | None = None):
            del command, timeout_sec
            msg = "disk"
            raise RuntimeError(msg)

    task = TaskMessage(instruction=INSTRUCTION)
    bridge = _Boom(tmp_path, task)
    first = _reply(proof(objective="0.40"), finish=False)
    second = ModelReply(
        None,
        (ToolCall("e", "exec", json.dumps({"command": "echo hi"})), ToolCall("f", "finish", "{}")),
        1,
        1,
        0,
        "scripted",
    )
    outcome = asyncio.run(HARNESS.run(task, bridge, ScriptedModel([first, second]), FakeClock()))
    assert outcome.error is None
    assert any(line.startswith("cost ") for line in bridge.logs)


def test_a_wheel_destination_symlink_is_not_clobbered(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"keep-me")
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "proof.whl").write_bytes(b"NEW-WHEEL-BYTES")
    work = tmp_path / "work"
    link_dir = work / "tmp" / ".wheels"
    link_dir.mkdir(parents=True)
    (link_dir / "proof.whl").symlink_to(secret)
    task = TaskMessage(instruction="deliverable: /app/out/design.md\n")
    bridge = LocalBridge(work, task)
    harness = LedgerVerifiedHarness(wheel_source=wheels)
    outcome = asyncio.run(
        harness.run(task, bridge, ScriptedModel([_reply("objective: 0.40\n", finish=True)]), FakeClock())
    )
    assert outcome.error is None
    assert secret.read_bytes() == b"keep-me"
    assert (link_dir / "proof.whl").is_symlink()


def _pdf_tj() -> bytes:
    stream = zlib.compress(b"(equation: 1 - 2) Tj\n(objective: 0.40) Tj\n")
    raw = (
        b"%PDF-1.4\n1 0 obj\n<< /Filter /FlateDecode /Length "
        + str(len(stream)).encode("ascii")
        + b" >>\nstream\n"
        + stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    if len(raw) < 64:
        raw += b"%" + (b" " * (64 - len(raw)))
    return raw


def test_markdown_inequalities_do_not_hide_or_erase_a_check(tmp_path: Path) -> None:
    hidden = (
        "stress=250 MPa\nphiMn,note\n0.90,ok\nobjective: 0.50\n"
        "M_u < phi*M_n\nstress=999 kN\nequation: 1 - 2\nphiMn,note\n9,bad\nFOS > 1.5\n"
    )
    bare = "deliverable: /app/out/design.md\nunit: stress MPa\ncode: phiMn 0 1\n"
    bad = _reply(hidden, finish=True)
    hidden_out, _bridge, model = _run(tmp_path, bare, [bad] * MODEL_TURN_CAP + [_spare()])
    assert hidden_out.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
    legit_dir = tmp_path / "legit"
    legit_dir.mkdir()
    legit = "Check M_u < phi*M_n before use.\n" + proof() + "Require FOS > 1.5.\n"
    sealed, _bridge, calls = _run(legit_dir, INSTRUCTION, [_reply(legit, finish=True)])
    assert len(calls.calls) == 1
    assert sealed.error is None


def test_left_nested_power_returns_and_a_negative_exponent_passes(tmp_path: Path) -> None:
    tower = "(" * 8 + "9" + "**12)" * 8
    bad = _reply(proof(equation=f"equation: {tower}"), finish=True)
    box: list[tuple[Outcome, LocalBridge, ScriptedModel]] = []

    def work() -> None:
        box.append(_run(tmp_path, INSTRUCTION, [bad] * MODEL_TURN_CAP + [_spare()]))

    started = time.perf_counter()
    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(2)
    assert not thread.is_alive()
    assert time.perf_counter() - started < 2
    outcome, _bridge, model = box[0]
    assert outcome.error == "gate failed; refused done"
    assert "correction check=residual" in model.calls[1][1]["content"]
    small = tmp_path / "small"
    small.mkdir()
    passed, _bridge, calls = _run(small, INSTRUCTION, [_reply(proof(equation="equation: 10**-3 - 0.001"), finish=True)])
    assert len(calls.calls) == 1
    assert passed.error is None


@pytest.mark.parametrize(
    ("instruction", "source"),
    [
        (
            (
                "Write the report. Read `/app/brief/notes.md` then put the memo at /app/out/design.md\n"
                "unit: stress MPa\nresidual: required\ncode: phiMn 0 1\n"
            ),
            "/app/brief/notes.md",
        ),
        (
            (
                "Using `/app/lib/spec.md` inspect the loads and write /app/out/design.md\n"
                "unit: stress MPa\nresidual: required\ncode: phiMn 0 1\n"
            ),
            "/app/lib/spec.md",
        ),
        (
            (
                "The file `/app/case/notes.md` (read this) and write the memo at /app/out/design.md\n"
                "unit: stress MPa\nresidual: required\ncode: phiMn 0 1\n"
            ),
            "/app/case/notes.md",
        ),
    ],
)
def test_input_cues_cannot_own_the_seal(tmp_path: Path, instruction: str, source: str) -> None:
    note = ToolCall("n", "write_file", json.dumps({"path": source, "content": proof(objective="0.85")}))
    replies = [
        _reply(proof(objective="0.40"), finish=False, extra=(note,)),
        _reply(proof(objective="0.90"), finish=True),
        _spare(),
    ]
    outcome, _bridge, _model = _run(tmp_path, instruction, replies)
    text = (tmp_path / "out" / "design.md").read_text()
    assert outcome.error is None
    assert "Best objective: 0.9" in outcome.final_message
    assert "0.85" not in outcome.final_message
    assert "0.90" in text
    assert source not in outcome.final_message


def test_ooxml_rows_and_pdf_operands_are_checked(tmp_path: Path) -> None:
    sheet = "<row>phiMn,note</row><row>0.90,ok</row>stress=250 MPa\nequation: 100/400 - 1/4\nobjective: 0.40\n"
    book = _binary_reply("/app/out/book.xlsx", base64.b64encode(_ooxml("xlsx", sheet)).decode("ascii"))
    sealed, _bridge, model = _run(
        tmp_path,
        "deliverable: /app/out/book.xlsx\nunit: stress MPa\nresidual: required\ncode: phiMn 0 1\n",
        [book, _spare()],
    )
    assert len(model.calls) == 1
    assert sealed.error is None
    payloads = {
        "tj": zlib.compress(b"[(equation: 1 - 2)] TJ\n"),
        "paren": zlib.compress(b"(equation: (1 - 2)) Tj\n"),
    }
    for name, stream in payloads.items():
        work = tmp_path / name
        work.mkdir()
        pdf = _binary_reply("/app/out/n.pdf", base64.b64encode(_direct_pdf(stream)).decode("ascii"))
        outcome, _bridge, calls = _run(work, "deliverable: /app/out/n.pdf\n", [pdf] * MODEL_TURN_CAP + [_spare()])
        assert outcome.error == "gate failed; refused done"
        assert "equation residual failed" in calls.calls[1][1]["content"]
    for name, builder in (("multi", _pdf_multi_length), ("obj12", _pdf_obj12)):
        work = tmp_path / name
        work.mkdir()
        pdf = _binary_reply("/app/out/n.pdf", base64.b64encode(builder(b"equation: 1 - 2\n")).decode("ascii"))
        outcome, _bridge, calls = _run(work, "deliverable: /app/out/n.pdf\n", [pdf] * MODEL_TURN_CAP + [_spare()])
        assert outcome.error == "gate failed; refused done"
        assert "equation residual failed: 1 - 2" in calls.calls[1][1]["content"]


def test_a_parent_symlink_is_not_followed_for_any_bridge(tmp_path: Path) -> None:
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "proof.whl").write_bytes(b"WHEEL-BYTES")
    for name, factory in (("local", _local_bridge), ("root", _root_bridge)):
        work = tmp_path / name
        victim = work / "victim"
        victim.mkdir(parents=True)
        secret = victim / "proof.whl"
        secret.write_bytes(b"keep-me")
        link_dir = work / "tmp"
        link_dir.mkdir()
        (link_dir / ".wheels").symlink_to(victim)
        task = TaskMessage(instruction="deliverable: /app/out/design.md\n")
        bridge = factory(work, task)
        harness = LedgerVerifiedHarness(wheel_source=wheels)
        outcome = asyncio.run(
            harness.run(task, bridge, ScriptedModel([_reply("objective: 0.40\n", finish=True)]), FakeClock())
        )
        assert outcome.error is None
        assert secret.read_bytes() == b"keep-me"


def test_mixed_prose_outputs_and_a_backticked_binary_input(tmp_path: Path) -> None:
    instruction = "Write `/app/out/a.md` and the sheet at /app/out/design.md\n"
    extra = ToolCall("b", "write_file", json.dumps({"path": "/app/out/design.md", "content": "objective: 0.40\n"}))
    outcome, _bridge, model = _run(
        tmp_path, instruction, [_reply("objective: 0.40\n", "/app/out/a.md", finish=True, extra=(extra,))]
    )
    assert len(model.calls) == 1
    assert outcome.error is None
    assert "/app/out/a.md" in outcome.final_message
    assert "/app/out/design.md" in outcome.final_message
    other = tmp_path / "scan"
    other.mkdir()
    scan = "See `/app/scans/photo.pdf` and write the memo at /app/out/design.md\n"
    sealed, _bridge, calls = _run(other, scan, [_reply("objective: 0.40\n", finish=True)])
    assert len(calls.calls) == 1
    assert sealed.error is None
    assert "Best objective: 0.4" in sealed.final_message
    assert not (other / "scans" / "photo.pdf").exists()
    assert "/app/scans/photo.pdf" not in sealed.final_message


def test_a_multiline_tag_cannot_hide_an_equation(tmp_path: Path) -> None:
    bad_body = '<w:t\n w:val="1">equation: 1 - 2</w:t>\nobjective: 0.40\n'
    bad = _binary_reply("/app/out/n.docx", base64.b64encode(_ooxml("docx", bad_body)).decode("ascii"))
    hidden, _bridge, model = _run(tmp_path, "deliverable: /app/out/n.docx\n", [bad] * MODEL_TURN_CAP + [_spare()])
    assert hidden.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
    page = tmp_path / "html"
    page.mkdir()
    html = '<p\n class="eq">equation: 1 - 2</p>\nobjective: 0.40\n'
    rejected, _bridge, calls = _run(
        page,
        "deliverable: /app/out/n.html\n",
        [_reply(html, "/app/out/n.html", finish=True)] * MODEL_TURN_CAP + [_spare()],
    )
    assert rejected.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in calls.calls[1][1]["content"]
    legit_dir = tmp_path / "legit"
    legit_dir.mkdir()
    legit_body = (
        '<w:t\n w:val="1">equation: 100/400 - 1/4</w:t>\nstress=250 MPa\nphiMn,note\n0.90,ok\nobjective: 0.40\n'
    )
    legit = _binary_reply("/app/out/n.docx", base64.b64encode(_ooxml("docx", legit_body)).decode("ascii"))
    sealed, _bridge, calls = _run(legit_dir, INSTRUCTION.replace(PATH, "/app/out/n.docx"), [legit, _spare()])
    assert len(calls.calls) == 1
    assert sealed.error is None


@pytest.mark.parametrize("cue", ["using", "see", "input", "use"])
def test_a_following_input_cue_keeps_the_output_path(tmp_path: Path, cue: str) -> None:
    instruction = f"Write the memo at /app/report.md {cue} /app/spec.md\n"
    outcome, _bridge, model = _run(tmp_path, instruction, [_reply("objective: 0.40\n", "/app/report.md", finish=True)])
    assert len(model.calls) == 1
    assert outcome.error is None
    assert "/app/report.md" in outcome.final_message
    assert "draft.md" not in outcome.final_message


@pytest.mark.parametrize("cue", ["based on", "from", "open", "load", "check", "after reading"])
def test_input_verbs_cannot_own_the_seal(tmp_path: Path, cue: str) -> None:
    instruction = (
        f"{cue} `/app/spec.md` and write the memo at /app/out/design.md\n"
        "unit: stress MPa\nresidual: required\ncode: phiMn 0 1\n"
    )
    note = ToolCall("n", "write_file", json.dumps({"path": "/app/spec.md", "content": proof(objective="0.85")}))
    replies = [
        _reply(proof(objective="0.40"), finish=False, extra=(note,)),
        _reply(proof(objective="0.90"), finish=True),
        _spare(),
    ]
    outcome, _bridge, _model = _run(tmp_path, instruction, replies)
    assert outcome.error is None
    assert "Best objective: 0.9" in outcome.final_message
    assert "0.85" not in outcome.final_message
    assert "/app/spec.md" not in outcome.final_message
    assert "0.90" in (tmp_path / "out" / "design.md").read_text()


@pytest.mark.parametrize("cue", ["open", "based on", "after reading"])
def test_a_binary_input_does_not_block_the_memo(tmp_path: Path, cue: str) -> None:
    instruction = f"{cue} `/app/site.png` and write the memo at /app/out/design.md\n"
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\xff" * 8).decode("ascii")
    extra = ToolCall("p", "write_file", json.dumps({"path": "/app/site.png", "content_base64": png}))
    outcome, _bridge, model = _run(tmp_path, instruction, [_reply("objective: 0.40\n", finish=True, extra=(extra,))])
    assert len(model.calls) == 1
    assert outcome.error is None
    assert "not utf-8" not in outcome.final_message
    assert "/app/site.png" not in outcome.final_message


def test_kerning_pretty_rows_and_a_long_stream_dict(tmp_path: Path) -> None:
    pretty = (
        "<row>\n  <c>phiMn</c>\n  <c>note</c>\n</row>\n<row>\n  <c>0.90</c>\n  <c>ok</c>\n</row>\n"
        "stress=250 MPa\nequation: 100/400 - 1/4\nobjective: 0.40\n"
    )
    book = _binary_reply("/app/out/book.xlsx", base64.b64encode(_ooxml("xlsx", pretty)).decode("ascii"))
    sealed, _bridge, model = _run(
        tmp_path,
        "deliverable: /app/out/book.xlsx\nunit: stress MPa\nresidual: required\ncode: phiMn 0 1\n",
        [book, _spare()],
    )
    assert len(model.calls) == 1
    assert sealed.error is None
    bad_kern = zlib.compress(b"[(equ) -2 (ation: 1 - 2)] TJ\n(objective: 0.40) Tj\n")
    good_kern = zlib.compress(b"[(equ) -2 (ation: 100/400 - 1/4)] TJ\n(objective: 0.40) Tj\n")
    work = tmp_path / "bad-kern"
    work.mkdir()
    pdf = _binary_reply("/app/out/n.pdf", base64.b64encode(_direct_pdf(bad_kern)).decode("ascii"))
    hidden, _bridge, calls = _run(work, "deliverable: /app/out/n.pdf\n", [pdf] * MODEL_TURN_CAP + [_spare()])
    assert hidden.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in calls.calls[1][1]["content"]
    work = tmp_path / "good-kern"
    work.mkdir()
    pdf = _binary_reply("/app/out/n.pdf", base64.b64encode(_direct_pdf(good_kern)).decode("ascii"))
    shown, _bridge, calls = _run(work, "deliverable: /app/out/n.pdf\n", [pdf, _spare()])
    assert len(calls.calls) == 1
    assert shown.error is None
    for name, builder in (("far", _pdf_far_filter), ("short", _pdf_short_length)):
        work = tmp_path / name
        work.mkdir()
        blob = _binary_reply("/app/out/n.pdf", base64.b64encode(builder(b"equation: 1 - 2\n")).decode("ascii"))
        outcome, _bridge, calls = _run(work, "deliverable: /app/out/n.pdf\n", [blob] * MODEL_TURN_CAP + [_spare()])
        assert outcome.error == "gate failed; refused done"
        assert "equation residual failed: 1 - 2" in calls.calls[1][1]["content"]


def test_a_bridge_without_task_does_not_follow_symlinks(tmp_path: Path) -> None:
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "proof.whl").write_bytes(b"WHEEL-BYTES")
    cases = (
        ("parent", True, False),
        ("leaf", False, True),
    )
    for name, parent, private in cases:
        work = tmp_path / name
        victim = work / "victim"
        victim.mkdir(parents=True)
        secret = victim / "proof.whl"
        secret.write_bytes(b"keep-me")
        link_dir = work / "tmp"
        link_dir.mkdir()
        if parent:
            (link_dir / ".wheels").symlink_to(victim, target_is_directory=True)
        else:
            (link_dir / ".wheels").mkdir()
            (link_dir / ".wheels" / "proof.whl").symlink_to(secret)
        task = TaskMessage(instruction="deliverable: /app/out/design.md\n")
        bridge = _StoreBridge(work) if private else _FolderBridge(work)
        harness = LedgerVerifiedHarness(wheel_source=wheels)
        outcome = asyncio.run(
            harness.run(task, bridge, ScriptedModel([_reply("objective: 0.40\n", finish=True)]), FakeClock())
        )
        assert outcome.error is None
        assert secret.read_bytes() == b"keep-me"


def test_a_cell_keeps_its_own_equation(tmp_path: Path) -> None:
    hidden = (
        ("html", "/app/out/n.html", "<tr><td>memo</td><td>equation: 1 - 2</td></tr>\nobjective: 0.40\n", False),
        ("xlsx", "/app/out/n.xlsx", "<row><c>memo</c><c>equation: 1 - 2</c></row>\nobjective: 0.40\n", True),
        (
            "docx",
            "/app/out/n.docx",
            "<w:tr><w:tc><w:t>memo</w:t></w:tc><w:tc><w:t>equation: 1 - 2</w:t></w:tc></w:tr>\nobjective: 0.40\n",
            True,
        ),
    )
    for kind, path, body, office in hidden:
        work = tmp_path / kind
        work.mkdir()
        payload = _ooxml(kind, body) if office else body.encode()
        reply = _binary_reply(path, base64.b64encode(payload).decode("ascii"))
        outcome, _bridge, model = _run(work, f"deliverable: {path}\n", [reply] * MODEL_TURN_CAP + [_spare()])
        assert outcome.error == "gate failed; refused done"
        assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
    valid = (
        "<w:tr><w:tc><w:t>equation: 100/400 - 1/4</w:t></w:tc><w:tc><w:t>ok</w:t></w:tc></w:tr>\n"
        "stress=250 MPa\nphiMn,note\n0.90,ok\nobjective: 0.40\n"
    )
    book = tmp_path / "valid-docx"
    book.mkdir()
    reply = _binary_reply("/app/out/n.docx", base64.b64encode(_ooxml("docx", valid)).decode("ascii"))
    sealed, _bridge, model = _run(book, INSTRUCTION.replace(PATH, "/app/out/n.docx"), [reply, _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    column = (
        "<row><c>equation: 100/400 - 1/4</c><c>ok</c></row>\nstress=250 MPa\nphiMn,note\n0.90,ok\nobjective: 0.40\n"
    )
    sheet = tmp_path / "valid-xlsx"
    sheet.mkdir()
    reply = _binary_reply("/app/out/book.xlsx", base64.b64encode(_ooxml("xlsx", column)).decode("ascii"))
    shown, _bridge, model = _run(
        sheet,
        "deliverable: /app/out/book.xlsx\nunit: stress MPa\nresidual: required\ncode: phiMn 0 1\n",
        [reply, _spare()],
    )
    assert len(model.calls) == 1
    assert shown.error is None


def test_a_bracket_inside_a_string_does_not_hide_the_equation(tmp_path: Path) -> None:
    bad = zlib.compress(b"[(equation: 1 - 2) (see [1])] TJ\n(objective: 0.40) Tj\n")
    good = zlib.compress(b"[(equation: 100/400) -20 ( - 1/4)] TJ\n(see [1]) Tj\n(objective: 0.40) Tj\n")
    pdf = _binary_reply("/app/out/n.pdf", base64.b64encode(_direct_pdf(bad)).decode("ascii"))
    hidden, _bridge, model = _run(tmp_path, "deliverable: /app/out/n.pdf\n", [pdf] * MODEL_TURN_CAP + [_spare()])
    assert hidden.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
    work = tmp_path / "cited"
    work.mkdir()
    pdf = _binary_reply("/app/out/n.pdf", base64.b64encode(_direct_pdf(good)).decode("ascii"))
    shown, _bridge, calls = _run(work, "deliverable: /app/out/n.pdf\n", [pdf, _spare()])
    assert len(calls.calls) == 1
    assert shown.error is None
    assert "see [1]" in deliverable_text("/app/out/n.pdf", (work / "out" / "n.pdf").read_bytes())


def test_coordinated_outputs_stay_when_an_input_follows(tmp_path: Path) -> None:
    shapes = (
        "Write /app/report.md and /app/table.csv using `/app/spec.md`\n",
        "Write /app/report.md and `/app/table.csv` using `/app/spec.md`\n",
        "/app/report.md and /app/table.csv using `/app/spec.md`\n",
    )
    for index, instruction in enumerate(shapes):
        work = tmp_path / str(index)
        work.mkdir()
        table = ToolCall("t", "write_file", json.dumps({"path": "/app/table.csv", "content": "objective: 0.40\n"}))
        outcome, _bridge, model = _run(
            work,
            instruction,
            [_reply("objective: 0.40\n", "/app/report.md", finish=True, extra=(table,))],
        )
        assert len(model.calls) == 1
        assert outcome.error is None
        assert "/app/report.md" in outcome.final_message
        assert "/app/table.csv" in outcome.final_message
        assert "/app/spec.md" not in outcome.final_message
        assert "draft.md" not in outcome.final_message


@pytest.mark.parametrize(
    "instruction",
    [
        "`/app/spec.md` contains the requirements and write the memo at /app/out/design.md\n",
        "Read /app/spec.md and /app/notes.md and write the memo at /app/out/design.md\n",
    ],
)
def test_framed_inputs_cannot_own_the_seal(tmp_path: Path, instruction: str) -> None:
    full = f"{instruction}unit: stress MPa\nresidual: required\ncode: phiMn 0 1\n"
    spec = ToolCall("s", "write_file", json.dumps({"path": "/app/spec.md", "content": proof(objective="0.85")}))
    notes = ToolCall("n", "write_file", json.dumps({"path": "/app/notes.md", "content": proof(objective="0.85")}))
    replies = [
        _reply(proof(objective="0.40"), finish=False, extra=(spec, notes)),
        _reply(proof(objective="0.90"), finish=True),
        _spare(),
    ]
    outcome, _bridge, _model = _run(tmp_path, full, replies)
    assert outcome.error is None
    assert "Best objective: 0.9" in outcome.final_message
    assert "0.85" not in outcome.final_message
    assert "/app/spec.md" not in outcome.final_message
    assert "/app/notes.md" not in outcome.final_message
    assert "0.90" in (tmp_path / "out" / "design.md").read_text()


def test_a_tiff_input_does_not_block_the_memo(tmp_path: Path) -> None:
    instruction = "`/app/site.tiff` contains the photo. Write the memo at /app/out/design.md\n"
    blob = base64.b64encode(b"II*\x00" + b"\x00" * 8).decode("ascii")
    extra = ToolCall("p", "write_file", json.dumps({"path": "/app/site.tiff", "content_base64": blob}))
    outcome, _bridge, model = _run(tmp_path, instruction, [_reply("objective: 0.40\n", finish=True, extra=(extra,))])
    assert len(model.calls) == 1
    assert outcome.error is None
    assert "not utf-8" not in outcome.final_message
    assert "/app/site.tiff" not in outcome.final_message


def test_a_pure_bridge_and_a_custom_workdir_do_not_follow_symlinks(tmp_path: Path) -> None:
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "proof.whl").write_bytes(b"WHEEL-BYTES")
    for name, parent in (("parent", True), ("leaf", False)):
        store = tmp_path / name
        store.mkdir()
        victim = tmp_path / f"{name}-victim"
        victim.mkdir()
        secret = victim / "proof.whl"
        secret.write_bytes(b"keep-me")
        link_dir = store / "tmp"
        link_dir.mkdir()
        if parent:
            (link_dir / ".wheels").symlink_to(victim, target_is_directory=True)
        else:
            (link_dir / ".wheels").mkdir()
            (link_dir / ".wheels" / "proof.whl").symlink_to(secret)
        task = TaskMessage(instruction="deliverable: /app/out/design.md\n")
        outcome = asyncio.run(
            LedgerVerifiedHarness(wheel_source=wheels).run(
                task,
                _StorageBridge(store),
                ScriptedModel([_reply("objective: 0.40\n", finish=True)]),
                FakeClock(),
            )
        )
        assert outcome.error is None
        assert secret.read_bytes() == b"keep-me"
    shifted = tmp_path / "shifted"
    victim = shifted / "victim"
    victim.mkdir(parents=True)
    secret = victim / "proof.whl"
    secret.write_bytes(b"keep-me")
    (shifted / ".wheels").symlink_to(victim, target_is_directory=True)
    task = TaskMessage(instruction="deliverable: /tmp/out/design.md\n", workdir="/tmp")
    outcome = asyncio.run(
        LedgerVerifiedHarness(wheel_source=wheels).run(
            task,
            _ShiftedBridge(shifted, "/tmp"),
            ScriptedModel([_reply("objective: 0.40\n", "/tmp/out/design.md", finish=True)]),
            FakeClock(),
        )
    )
    assert outcome.error is None
    assert secret.read_bytes() == b"keep-me"


def test_a_symlink_loop_does_not_crash(tmp_path: Path) -> None:
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "proof.whl").write_bytes(b"WHEEL-BYTES")
    file_work = tmp_path / "files"
    victim = file_work / "victim"
    victim.parent.mkdir(parents=True)
    victim.write_bytes(b"keep-me")
    link_dir = file_work / "tmp" / ".wheels"
    link_dir.mkdir(parents=True)
    (link_dir / "proof.whl").symlink_to(link_dir / "other.whl")
    (link_dir / "other.whl").symlink_to(link_dir / "proof.whl")
    task = TaskMessage(instruction="deliverable: /app/out/design.md\n")
    outcome = asyncio.run(
        LedgerVerifiedHarness(wheel_source=wheels).run(
            task, LocalBridge(file_work, task), ScriptedModel([_reply("objective: 0.40\n", finish=True)]), FakeClock()
        )
    )
    assert outcome.error is None
    assert victim.read_bytes() == b"keep-me"
    assert (link_dir / "proof.whl").is_symlink()
    dir_work = tmp_path / "dirs"
    secret = dir_work / "kept" / "proof.whl"
    secret.parent.mkdir(parents=True)
    secret.write_bytes(b"keep-me")
    first = dir_work / "tmp" / ".wheels"
    second = dir_work / "tmp" / ".wheels2"
    first.parent.mkdir(parents=True)
    first.symlink_to(second)
    second.symlink_to(first)
    task = TaskMessage(instruction="deliverable: /app/out/design.md\n")
    outcome = asyncio.run(
        LedgerVerifiedHarness(wheel_source=wheels).run(
            task, LocalBridge(dir_work, task), ScriptedModel([_reply("objective: 0.40\n", finish=True)]), FakeClock()
        )
    )
    assert outcome.error is None
    assert secret.read_bytes() == b"keep-me"
    assert first.is_symlink()


def test_a_bridge_with_no_storage_attribute_refuses_the_link(tmp_path: Path) -> None:
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "proof.whl").write_bytes(b"WHEEL-BYTES")

    def remote(links: set[str], victim: dict[str, bytes], files: dict[str, bytes]):
        class _Remote:
            __slots__ = ("logs",)

            def __init__(self) -> None:
                self.logs: list[str] = []

            async def exec(self, command: str, timeout_sec: int | None = None):
                del timeout_sec
                match = re.search(r"test -L (\S+)", command)
                if match is None:
                    return ExecResult(0, "")
                relative = match.group(1).strip("'\"")
                linked = any(relative == link or relative.startswith(f"{link}/") for link in links)
                return ExecResult(0, "LINK" if linked else "FILE")

            async def read_file(self, path: str) -> bytes | None:
                return files.get(path)

            async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
                del append
                relative = path.lstrip("/")
                if any(relative == link or relative.startswith(f"{link}/") for link in links):
                    victim["data"] = content
                    return True
                files[path] = content
                return True

            async def http(
                self,
                method: str,
                url: str,
                headers: dict[str, str] | None = None,
                body: bytes | None = None,
                timeout_sec: int | None = None,
            ):
                del method, url, headers, body, timeout_sec
                return HttpResult(ok=False, error="no")

            async def log(self, text: str) -> None:
                self.logs.append(text)

            async def usage(
                self, model: str | None, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0
            ) -> None:
                del model, input_tokens, output_tokens, cache_read_tokens

        return _Remote()

    for name in ("tmp/.wheels", "tmp/.wheels/proof.whl"):
        victim = {"data": b"keep-me"}
        files: dict[str, bytes] = {}
        bridge = remote({name}, victim, files)
        task = TaskMessage(instruction="deliverable: /app/out/design.md\n")
        outcome = asyncio.run(
            LedgerVerifiedHarness(wheel_source=wheels).run(
                task, bridge, ScriptedModel([_reply("objective: 0.40\n", finish=True)]), FakeClock()
            )
        )
        assert outcome.error is None
        assert victim["data"] == b"keep-me"
    folder = tmp_path / "slots"
    folder.mkdir()
    secret = tmp_path / "slots-victim" / "proof.whl"
    secret.parent.mkdir()
    secret.write_bytes(b"keep-me")
    (folder / "tmp").mkdir()
    (folder / "tmp" / ".wheels").symlink_to(secret.parent, target_is_directory=True)

    class _Slots:
        __slots__ = ("_dir", "logs")

        def __init__(self, storage: Path) -> None:
            self._dir = str(storage)
            self.logs: list[str] = []

        async def exec(self, command: str, timeout_sec: int | None = None):
            del timeout_sec
            return _probe_reply(Path(self._dir), command)

        async def read_file(self, path: str) -> bytes | None:
            mapped = (Path(self._dir) / path.lstrip("/")).resolve()
            return mapped.read_bytes() if mapped.is_file() else None

        async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
            del append
            mapped = (Path(self._dir) / path.lstrip("/")).resolve()
            mapped.parent.mkdir(parents=True, exist_ok=True)
            mapped.write_bytes(content)
            return True

        async def http(
            self,
            method: str,
            url: str,
            headers: dict[str, str] | None = None,
            body: bytes | None = None,
            timeout_sec: int | None = None,
        ):
            del method, url, headers, body, timeout_sec
            return HttpResult(ok=False, error="no")

        async def log(self, text: str) -> None:
            self.logs.append(text)

        async def usage(
            self, model: str | None, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0
        ) -> None:
            del model, input_tokens, output_tokens, cache_read_tokens

    task = TaskMessage(instruction="deliverable: /app/out/design.md\n")
    outcome = asyncio.run(
        LedgerVerifiedHarness(wheel_source=wheels).run(
            task, _Slots(folder), ScriptedModel([_reply("objective: 0.40\n", finish=True)]), FakeClock()
        )
    )
    assert outcome.error is None
    assert secret.read_bytes() == b"keep-me"


def test_same_row_cells_keep_a_later_value(tmp_path: Path) -> None:
    bad = (
        "<row><c>note</c><c>phiMn</c></row>"
        '<row><c a="x > y">equation: 1 - 2\nstill</c><c>1.5</c></row>\n'
        "objective: 0.40\n"
    )
    word = (
        "<w:tr><w:tc><w:t>note</w:t></w:tc><w:tc><w:t>phiMn</w:t></w:tc></w:tr>"
        "<w:tr><w:tc><w:p><w:t>equation: 1 - 2</w:t></w:p><w:p><w:t>more</w:t></w:p></w:tc>"
        "<w:tc><w:t>1.5</w:t></w:tc></w:tr>\nobjective: 0.40\n"
    )
    html = "<tr><td>note</td><td>phiMn</td></tr><tr><td>objective: -1</td><td>1.5</td></tr>\nobjective: 0.40\n"
    for name, path, body, office in (
        ("sheet", "/app/out/n.xlsx", bad, True),
        ("doc", "/app/out/n.docx", word, True),
        ("page", "/app/out/n.html", html, False),
    ):
        work = tmp_path / name
        work.mkdir()
        payload = _ooxml("xlsx" if path.endswith("xlsx") else "docx", body) if office else body.encode()
        if path.endswith("html"):
            payload = body.encode()
        reply = _binary_reply(path, base64.b64encode(payload).decode("ascii"))
        outcome, _bridge, model = _run(
            work,
            f"deliverable: {path}\ncode: phiMn 0 1\n",
            [reply] * MODEL_TURN_CAP + [_spare()],
        )
        assert outcome.error == "gate failed; refused done"
        detail = model.calls[1][1]["content"]
        assert "phiMn=1.5 outside [0, 1]" in detail or "objective is not positive: -1" in detail
    legit = (
        "<row><c>note</c><c>phiMn</c></row>"
        '<row><c a="x > y">see, later</c><c>0.90</c></row>\n'
        "stress=250 MPa\nequation: 100/400 - 1/4\nobjective: 0.40\n"
    )
    work = tmp_path / "legit"
    work.mkdir()
    reply = _binary_reply("/app/out/book.xlsx", base64.b64encode(_ooxml("xlsx", legit)).decode("ascii"))
    sealed, _bridge, model = _run(
        work,
        "deliverable: /app/out/book.xlsx\nunit: stress MPa\nresidual: required\ncode: phiMn 0 1\n",
        [reply, _spare()],
    )
    assert len(model.calls) == 1
    assert sealed.error is None


def test_an_output_verb_beats_a_parenthetical_input(tmp_path: Path) -> None:
    bad = "Write /app/report.md (contains the summary) and /app/table.csv\n"
    table = ToolCall(
        "t", "write_file", json.dumps({"path": "/app/table.csv", "content": "equation: 1 - 2\nobjective: 0.40\n"})
    )
    hidden, _bridge, model = _run(
        tmp_path,
        bad,
        [_reply("objective: 0.40\n", "/app/report.md", finish=True, extra=(table,))] * MODEL_TURN_CAP + [_spare()],
    )
    assert hidden.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
    work = tmp_path / "legit"
    work.mkdir()
    good = ToolCall(
        "t",
        "write_file",
        json.dumps({"path": "/app/table.csv", "content": "equation: 100/400 - 1/4\nobjective: 0.40\n"}),
    )
    sealed, _bridge, calls = _run(
        work, bad, [_reply("objective: 0.40\n", "/app/report.md", finish=True, extra=(good,))]
    )
    assert len(calls.calls) == 1
    assert sealed.error is None
    assert "/app/table.csv" in sealed.final_message


@pytest.mark.parametrize("verb", ["provides", "specifies", "describes", "gives", "stores"])
def test_more_input_verbs_cannot_own_the_seal(tmp_path: Path, verb: str) -> None:
    instruction = (
        f"`/app/spec.md` {verb} the requirements and write the memo at /app/out/design.md\n"
        "unit: stress MPa\nresidual: required\ncode: phiMn 0 1\n"
    )
    spec = ToolCall("s", "write_file", json.dumps({"path": "/app/spec.md", "content": proof(objective="0.85")}))
    replies = [
        _reply(proof(objective="0.40"), finish=False, extra=(spec,)),
        _reply(proof(objective="0.90"), finish=True),
        _spare(),
    ]
    outcome, _bridge, _model = _run(tmp_path, instruction, replies)
    assert outcome.error is None
    assert "Best objective: 0.9" in outcome.final_message
    assert "/app/spec.md" not in outcome.final_message
    assert "0.90" in (tmp_path / "out" / "design.md").read_text()


def test_abbreviations_and_sentence_marks_keep_their_clause(tmp_path: Path) -> None:
    shapes = (
        "Read e.g. /app/spec.md and write /app/out/design.md.\n",
        "Write /app/out/design.md! `/app/spec.md` is the input.\n",
        "Read i.e. /app/spec.md; write /app/out/design.md.\n",
    )
    for index, instruction in enumerate(shapes):
        work = tmp_path / str(index)
        work.mkdir()
        full = f"{instruction}unit: stress MPa\nresidual: required\ncode: phiMn 0 1\n"
        spec = ToolCall("s", "write_file", json.dumps({"path": "/app/spec.md", "content": proof(objective="0.85")}))
        replies = [
            _reply(proof(objective="0.40"), finish=False, extra=(spec,)),
            _reply(proof(objective="0.90"), finish=True),
            _spare(),
        ]
        outcome, _bridge, _model = _run(work, full, replies)
        assert outcome.error is None
        assert "Best objective: 0.9" in outcome.final_message
        assert "/app/spec.md" not in outcome.final_message
        assert "0.90" in (work / "out" / "design.md").read_text()
    question = "Did you read /app/spec.md? /app/report.md is the deliverable.\n"
    work = tmp_path / "question"
    work.mkdir()
    outcome, _bridge, model = _run(work, question, [_reply("objective: 0.40\n", "/app/report.md", finish=True)])
    assert len(model.calls) == 1
    assert outcome.error is None
    assert "/app/report.md" in outcome.final_message
    assert "/app/spec.md" not in outcome.final_message


@pytest.mark.parametrize("suffix", ["ts", "js", "rs", "py", "PY", "yaml", "tsv", "html"])
def test_an_explicit_code_deliverable_is_scored(tmp_path: Path, suffix: str) -> None:
    path = f"/app/solver.{suffix}"
    bad = "equation: 1 - 2\nobjective: 0.40\n"
    prose = (
        f"Write {path} and /app/report.md.\n"
        if suffix in {"py", "PY", "yaml", "tsv", "html"}
        else f"Write `{path}` and `/app/report.md`.\n"
    )
    if suffix == "PY":
        prose = "Write /app/Solver.PY and /app/report.md.\n"
        path = "/app/Solver.PY"
    reply = _reply(
        "objective: 0.40\n",
        "/app/report.md",
        finish=True,
        extra=(ToolCall("c", "write_file", json.dumps({"path": path, "content": bad})),),
    )
    hidden, _bridge, model = _run(tmp_path, prose, [reply] * MODEL_TURN_CAP + [_spare()])
    assert hidden.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
    work = tmp_path / "legit"
    work.mkdir()
    good = _reply(
        "objective: 0.40\n",
        "/app/report.md",
        finish=True,
        extra=(
            ToolCall(
                "c", "write_file", json.dumps({"path": path, "content": "equation: 100/400 - 1/4\nobjective: 0.40\n"})
            ),
        ),
    )
    sealed, _bridge, calls = _run(work, prose, [good])
    assert len(calls.calls) == 1
    assert sealed.error is None
    assert path in sealed.final_message


def test_pdf_quote_operators_show_the_string(tmp_path: Path) -> None:
    bad = zlib.compress(b"(equation: 1 - 2)'\n(objective: 0.40)\"\n")
    good = zlib.compress(b"(equation: 100/400 - 1/4)'\n(objective: 0.40)\"\n")
    pdf = _binary_reply("/app/out/n.pdf", base64.b64encode(_direct_pdf(bad)).decode("ascii"))
    hidden, _bridge, model = _run(tmp_path, "deliverable: /app/out/n.pdf\n", [pdf] * MODEL_TURN_CAP + [_spare()])
    assert hidden.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
    work = tmp_path / "legit"
    work.mkdir()
    pdf = _binary_reply("/app/out/n.pdf", base64.b64encode(_direct_pdf(good)).decode("ascii"))
    shown, _bridge, calls = _run(work, "deliverable: /app/out/n.pdf\n", [pdf, _spare()])
    assert len(calls.calls) == 1
    assert shown.error is None


def test_clause_binding_stays_near_linear() -> None:
    instruction = "\n".join(f"Write /app/f{index}.md and /app/g{index}.txt." for index in range(200)) + "\n"
    started = time.perf_counter()
    found = parse_obligations(instruction, "/app")
    elapsed = time.perf_counter() - started
    assert len(found.files) == 400
    assert elapsed < 0.25


def test_a_tj_array_is_one_string(tmp_path: Path) -> None:
    bad = (
        b"[(equation: 1 - 1) -20 ( - 2)] TJ\n(objective: 0.40) Tj\n",
        b"[(equation: 100/400 - 1/4) -20 ( - 5)] TJ\n(objective: 0.40) Tj\n",
    )
    good = (
        b"[(equation: 100/400) -20 ( - 1/4)] TJ\n(objective: 0.40) Tj\n",
        b"[(equation: 1 - 2) -20 ( + 1)] TJ\n(objective: 0.40) Tj\n",
        b"[(equ) -20 (ation: 1 - 2 + 1)] TJ\n(objective: 0.40) Tj\n",
    )
    for index, payload in enumerate(bad):
        work = tmp_path / f"bad-{index}"
        work.mkdir()
        blob = zlib.compress(payload)
        pdf = _binary_reply("/app/out/n.pdf", base64.b64encode(_direct_pdf(blob)).decode("ascii"))
        outcome, _bridge, model = _run(work, "deliverable: /app/out/n.pdf\n", [pdf] * MODEL_TURN_CAP + [_spare()])
        assert outcome.error == "gate failed; refused done"
        assert "equation residual failed" in model.calls[1][1]["content"]
    for index, payload in enumerate(good):
        work = tmp_path / f"good-{index}"
        work.mkdir()
        blob = zlib.compress(payload)
        pdf = _binary_reply("/app/out/n.pdf", base64.b64encode(_direct_pdf(blob)).decode("ascii"))
        outcome, _bridge, model = _run(work, "deliverable: /app/out/n.pdf\n", [pdf, _spare()])
        assert len(model.calls) == 1
        assert outcome.error is None


@pytest.mark.parametrize(
    "instruction",
    [
        "Write /app/out/design.md. `/app/spec.md` is the input.\n",
        "Write /app/out/design.md; `/app/spec.md` holds the loads.\n",
        "Write /app/out/design.md\n`/app/spec.md` lists the requirements.\n",
    ],
)
def test_a_verb_does_not_cross_a_sentence(tmp_path: Path, instruction: str) -> None:
    full = f"{instruction}unit: stress MPa\nresidual: required\ncode: phiMn 0 1\n"
    spec = ToolCall("s", "write_file", json.dumps({"path": "/app/spec.md", "content": proof(objective="0.85")}))
    replies = [
        _reply(proof(objective="0.40"), finish=False, extra=(spec,)),
        _reply(proof(objective="0.90"), finish=True),
        _spare(),
    ]
    outcome, _bridge, _model = _run(tmp_path, full, replies)
    assert outcome.error is None
    assert "Best objective: 0.9" in outcome.final_message
    assert "/app/spec.md" not in outcome.final_message
    assert "0.90" in (tmp_path / "out" / "design.md").read_text()


def test_a_deliverable_in_its_own_sentence_is_kept(tmp_path: Path) -> None:
    instruction = "Read /app/spec.md. /app/report.md is the deliverable.\n"
    outcome, _bridge, model = _run(tmp_path, instruction, [_reply("objective: 0.40\n", "/app/report.md", finish=True)])
    assert len(model.calls) == 1
    assert outcome.error is None
    assert "/app/report.md" in outcome.final_message
    assert "draft.md" not in outcome.final_message
    assert "/app/spec.md" not in outcome.final_message


@pytest.mark.parametrize("verb", ["has", "holds", "lists", "defines", "contains", "is the input"])
def test_an_input_declaration_cannot_own_the_seal(tmp_path: Path, verb: str) -> None:
    instruction = (
        f"`/app/spec.md` {verb} the requirements and write the memo at /app/out/design.md\n"
        "unit: stress MPa\nresidual: required\ncode: phiMn 0 1\n"
    )
    spec = ToolCall("s", "write_file", json.dumps({"path": "/app/spec.md", "content": proof(objective="0.85")}))
    replies = [
        _reply(proof(objective="0.40"), finish=False, extra=(spec,)),
        _reply(proof(objective="0.90"), finish=True),
        _spare(),
    ]
    outcome, _bridge, _model = _run(tmp_path, instruction, replies)
    assert outcome.error is None
    assert "Best objective: 0.9" in outcome.final_message
    assert "/app/spec.md" not in outcome.final_message
    assert "0.90" in (tmp_path / "out" / "design.md").read_text()


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/app/solver.py", "objective: 0.40\n"),
        ("/app/params.yaml", "objective: 0.40\n"),
        ("/app/params.yml", "objective: 0.40\n"),
        ("/app/results.tsv", "objective: 0.40\n"),
        ("/app/tune.toml", "objective: 0.40\n"),
    ],
)
def test_a_text_deliverable_is_scored(tmp_path: Path, path: str, body: str) -> None:
    outcome, _bridge, model = _run(tmp_path, f"Write `{path}`.\n", [_reply(body, path, finish=True)])
    assert len(model.calls) == 1
    assert outcome.error is None
    assert path in outcome.final_message
    assert "draft.md" not in outcome.final_message


def test_coordinated_text_suffixes_and_a_binary_are_not_one_list(tmp_path: Path) -> None:
    instruction = "Write `/app/report.md` and `/app/results.tsv`.\n"
    table = ToolCall("t", "write_file", json.dumps({"path": "/app/results.tsv", "content": "objective: 0.40\n"}))
    outcome, _bridge, _model = _run(
        tmp_path, instruction, [_reply("objective: 0.40\n", "/app/report.md", finish=True, extra=(table,))]
    )
    assert outcome.error is None
    assert "/app/report.md" in outcome.final_message
    assert "/app/results.tsv" in outcome.final_message
    binary = "`/app/site.tiff` contains the photo. Write `/app/solver.py`.\n"
    work = tmp_path / "bin"
    work.mkdir()
    blob = base64.b64encode(b"II*\x00" + b"\x00" * 8).decode("ascii")
    extra = ToolCall("p", "write_file", json.dumps({"path": "/app/site.tiff", "content_base64": blob}))
    sealed, _bridge, calls = _run(
        work, binary, [_reply("objective: 0.40\n", "/app/solver.py", finish=True, extra=(extra,))]
    )
    assert len(calls.calls) == 1
    assert sealed.error is None
    assert "/app/solver.py" in sealed.final_message
    assert "/app/site.tiff" not in sealed.final_message


def test_every_cell_is_visible(tmp_path: Path) -> None:
    legit = (
        "<row><c>phiMn</c><c>note</c></row><row><c>0.90</c><c/></row>"
        "stress=250 MPa\nequation: 100/400 - 1/4\nobjective: 0.40\n"
    )
    book = _binary_reply("/app/out/book.xlsx", base64.b64encode(_ooxml("xlsx", legit)).decode("ascii"))
    sealed, _bridge, model = _run(
        tmp_path,
        "deliverable: /app/out/book.xlsx\nunit: stress MPa\nresidual: required\ncode: phiMn 0 1\n",
        [book, _spare()],
    )
    assert len(model.calls) == 1
    assert sealed.error is None
    hidden = (
        "<tr><td>phiMn</td><td>note</td></tr>"
        "<tr><td>0.40</td><td></td></tr>"
        "<tr><td>0.40</td><td>line\n2</td></tr>"
        "<tr><td>0.40</td><td/></tr>"
        "<tr><td>1.5</td><td>bad</td></tr>\nobjective: 0.40\n"
    )
    work = tmp_path / "html"
    work.mkdir()
    rejected, _bridge, calls = _run(
        work,
        "deliverable: /app/out/n.html\ncode: phiMn 0 1\n",
        [_reply(hidden, "/app/out/n.html", finish=True)] * MODEL_TURN_CAP + [_spare()],
    )
    assert rejected.error == "gate failed; refused done"
    assert "phiMn=1.5 outside [0, 1]" in calls.calls[1][1]["content"]
    sheet = (
        "<row><c>memo</c><c>objective: -1</c></row>\n"
        "<row><c>equation: 1 - 2</c><c>x</c></row>\n"
        "<row><c>phiMn</c><c>note</c></row><row><c>0.90</c><c>ok</c></row>\n"
    )
    work = tmp_path / "xlsx"
    work.mkdir()
    blob = _binary_reply("/app/out/n.xlsx", base64.b64encode(_ooxml("xlsx", sheet)).decode("ascii"))
    failed, _bridge, calls = _run(work, "deliverable: /app/out/n.xlsx\n", [blob] * MODEL_TURN_CAP + [_spare()])
    detail = calls.calls[1][1]["content"]
    assert failed.error == "gate failed; refused done"
    assert "objective is not positive: -1" in detail or "equation residual failed: 1 - 2" in detail


def _gate(path: str, *, code: bool = False) -> str:
    lines = [f"deliverable: {path}", "unit: stress MPa", "residual: required"]
    if code:
        lines.append("code: phiMn 0 1")
    return "\n".join(lines) + "\n"


def _blob_reply(path: str, blob: bytes) -> ModelReply:
    return _binary_reply(path, base64.b64encode(blob).decode("ascii"))


def _docx_paragraphs(equation: str) -> bytes:
    document = Document()
    document.add_paragraph("stress=250 MPa")
    document.add_paragraph(equation)
    document.add_paragraph("objective: 0.40")
    buf = io.BytesIO()
    document.save(buf)
    blob = buf.getvalue()
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        assert package.read("word/document.xml").lstrip().startswith(b"<?xml")
        assert "docProps/thumbnail.jpeg" in package.namelist()
    return blob


def _openpyxl_paragraphs(equation: str) -> bytes:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet["A1"] = "stress=250 MPa"
    sheet["A2"] = equation
    sheet["A3"] = "objective: 0.40"
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


def _xlsx_paragraphs(equation: str) -> bytes:
    buf = io.BytesIO()
    book = xlsxwriter.Workbook(buf, {"in_memory": True})
    sheet = book.add_worksheet()
    for index, line in enumerate(("stress=250 MPa", equation, "objective: 0.40")):
        sheet.write(index, 0, line)
    book.close()
    blob = buf.getvalue()
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        assert package.read("xl/sharedStrings.xml").startswith(b"<?xml")
        assert package.read("xl/worksheets/sheet1.xml").startswith(b"<?xml")
    return blob


def _pptx_paragraphs(equation: str) -> bytes:
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    frame = slide.shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(8), Inches(3)).text_frame
    frame.text = "stress=250 MPa"
    frame.add_paragraph().text = equation
    frame.add_paragraph().text = "objective: 0.40"
    buf = io.BytesIO()
    deck.save(buf)
    blob = buf.getvalue()
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        part = next(
            name for name in package.namelist() if name.startswith("ppt/slides/slide") and name.endswith(".xml")
        )
        assert package.read(part).lstrip().startswith(b"<?xml")
    return blob


def _html_paragraphs(equation: str) -> bytes:
    return (
        f"<!DOCTYPE html><html><body><p>stress=250 MPa</p><p>{equation}</p><p>objective: 0.40</p></body></html>"
    ).encode()


def _office_pair(tmp_path: Path, name: str, path: str, bad: bytes, good: bytes) -> None:
    work = tmp_path / name
    work.mkdir()
    outcome, _bridge, model = _run(work, _gate(path), [_blob_reply(path, bad)] * MODEL_TURN_CAP + [_spare()])
    assert outcome.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
    sealed_dir = tmp_path / f"{name}-legit"
    sealed_dir.mkdir()
    sealed, _bridge, model = _run(sealed_dir, _gate(path), [_blob_reply(path, good), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None


def test_a_real_office_paragraph_is_not_glued(tmp_path: Path) -> None:
    bad = "equation: 1 - 2"
    good = "equation: 100/400 - 1/4"
    _office_pair(tmp_path, "docx", "/app/out/n.docx", _docx_paragraphs(bad), _docx_paragraphs(good))
    _office_pair(tmp_path, "xlsx", "/app/out/n.xlsx", _openpyxl_paragraphs(bad), _openpyxl_paragraphs(good))
    _office_pair(tmp_path, "shared", "/app/out/n.xlsx", _xlsx_paragraphs(bad), _xlsx_paragraphs(good))
    _office_pair(tmp_path, "pptx", "/app/out/n.pptx", _pptx_paragraphs(bad), _pptx_paragraphs(good))
    _office_pair(tmp_path, "html", "/app/out/n.html", _html_paragraphs(bad), _html_paragraphs(good))


def test_a_label_colon_does_not_make_the_input_a_deliverable(tmp_path: Path) -> None:
    instruction = "Input: /app/spec.md\nOutput: /app/out/report.md\nunit: stress MPa\nresidual: required\n"
    spec = ToolCall(
        "s",
        "write_file",
        json.dumps({"path": "/app/spec.md", "content": "equation: 1 - 2\nobjective: 0.10\n"}),
    )
    outcome, _bridge, _model = _run(
        tmp_path,
        instruction,
        [_reply(proof(objective="0.90"), "/app/out/report.md", finish=True, extra=(spec,))],
    )
    assert outcome.error is None
    assert "Best objective: 0.9" in outcome.final_message
    assert "/app/spec.md" not in outcome.final_message
    work = tmp_path / "objective"
    work.mkdir()
    labeled = ToolCall("s", "write_file", json.dumps({"path": "/app/spec.md", "content": "objective: 0.10\n"}))
    outcome, _bridge, _model = _run(
        work,
        instruction,
        [_reply(proof(objective="0.90"), "/app/out/report.md", finish=True, extra=(labeled,))],
    )
    assert outcome.error is None
    assert "Best objective: 0.9" in outcome.final_message
    assert "/app/spec.md" not in outcome.final_message


def test_an_absolute_wheel_link_is_refused(tmp_path: Path) -> None:
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "proof.whl").write_bytes(b"WHEEL-BYTES")
    for link in ("/tmp/.wheels", "/tmp/.wheels/proof.whl"):
        victim = {"data": b"keep-me"}
        files: dict[str, bytes] = {}
        task = TaskMessage(instruction="deliverable: /app/out/design.md\n")
        outcome = asyncio.run(
            LedgerVerifiedHarness(wheel_source=wheels).run(
                task,
                _AbsoluteBridge({link}, victim, files),
                ScriptedModel([_reply("objective: 0.40\n", finish=True)]),
                FakeClock(),
            )
        )
        assert outcome.error is None
        assert victim["data"] == b"keep-me"
        assert files["/app/out/design.md"] == b"objective: 0.40\n"


def test_a_wrapped_cell_is_visible(tmp_path: Path) -> None:
    def body(equation: str, *, declared: bool) -> str:
        row = (
            "<w:tr>"
            f"<w:ins><w:tc><w:p><w:r><w:t>{equation}</w:t></w:r></w:p></w:tc></w:ins>"
            "<w:sdt><w:sdtContent><w:tc><w:p><w:r><w:t>objective: 0.40</w:t></w:r></w:p></w:tc></w:sdtContent></w:sdt>"
            "<w:customXml><w:tc><w:p><w:r><w:t>stress=250 MPa</w:t></w:r></w:p></w:tc></w:customXml>"
            "</w:tr>"
        )
        if not declared:
            return row
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:tbl>{row}</w:tbl></w:body></w:document>"
        )

    path = "/app/out/n.docx"
    for name, declared in (("fragment", False), ("declared", True)):
        work = tmp_path / name
        work.mkdir()
        blob = _ooxml("docx", body("equation: 1 - 2", declared=declared))
        outcome, _bridge, model = _run(work, _gate(path), [_blob_reply(path, blob)] * MODEL_TURN_CAP + [_spare()])
        assert outcome.error == "gate failed; refused done"
        assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
        legit = tmp_path / f"{name}-legit"
        legit.mkdir()
        blob = _ooxml("docx", body("equation: 100/400 - 1/4", declared=declared))
        sealed, _bridge, model = _run(legit, _gate(path), [_blob_reply(path, blob), _spare()])
        assert len(model.calls) == 1
        assert sealed.error is None


def _docx_table(value: str, *, poison: bool) -> bytes:
    document = Document()
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "phiMn"
    table.cell(0, 1).text = "note"
    table.cell(1, 0).text = value
    table.cell(1, 1).text = "ok"
    document.add_paragraph("stress=250 MPa")
    document.add_paragraph("equation: 100/400 - 1/4")
    document.add_paragraph("objective: 0.40")
    if poison:
        document.add_paragraph("left\rright")
        document.add_paragraph("z" * 200_000)
    buf = io.BytesIO()
    document.save(buf)
    blob = buf.getvalue()
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        assert "docProps/thumbnail.jpeg" in package.namelist()
    return blob


def test_a_real_docx_table_ignores_the_thumbnail(tmp_path: Path) -> None:
    path = "/app/out/n.docx"
    outcome, _bridge, model = _run(
        tmp_path,
        _gate(path, code=True),
        [_blob_reply(path, _docx_table("1.5", poison=True))] * MODEL_TURN_CAP + [_spare()],
    )
    assert outcome.error == "gate failed; refused done"
    detail = model.calls[1][1]["content"]
    assert "phiMn=1.5 outside [0, 1]" in detail
    assert "column phiMn missing" not in detail
    work = tmp_path / "legit"
    work.mkdir()
    sealed, _bridge, model = _run(
        work, _gate(path, code=True), [_blob_reply(path, _docx_table("0.90", poison=False)), _spare()]
    )
    assert len(model.calls) == 1
    assert sealed.error is None


def _xlsx_code(value: float) -> bytes:
    buf = io.BytesIO()
    book = xlsxwriter.Workbook(buf, {"in_memory": True})
    sheet = book.add_worksheet()
    sheet.write(0, 0, "phiMn")
    sheet.write(0, 1, "note")
    sheet.write(1, 0, value)
    sheet.write(1, 1, "ok")
    sheet.write(2, 0, "stress=250 MPa")
    sheet.write(3, 0, "equation: 100/400 - 1/4")
    sheet.write(4, 0, "objective: 0.40")
    book.close()
    blob = buf.getvalue()
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        shared = package.read("xl/sharedStrings.xml")
        assert shared.startswith(b"<?xml")
        assert b"phiMn" in shared
        assert b't="s"' in package.read("xl/worksheets/sheet1.xml")
    return blob


def test_a_shared_string_header_is_the_column(tmp_path: Path) -> None:
    path = "/app/out/n.xlsx"
    outcome, _bridge, model = _run(
        tmp_path,
        _gate(path, code=True),
        [_blob_reply(path, _xlsx_code(1.5))] * MODEL_TURN_CAP + [_spare()],
    )
    assert outcome.error == "gate failed; refused done"
    detail = model.calls[1][1]["content"]
    assert "phiMn=1.5 outside [0, 1]" in detail
    assert "column phiMn missing" not in detail
    work = tmp_path / "legit"
    work.mkdir()
    sealed, _bridge, model = _run(work, _gate(path, code=True), [_blob_reply(path, _xlsx_code(0.90)), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None


def test_html_text_between_cells_stays_visible(tmp_path: Path) -> None:
    path = "/app/out/n.html"
    bad = "<tr><td>phiMn</td> equation: 1 - 2 <td>note</td></tr>\nstress=250 MPa\nobjective: 0.40\n"
    outcome, _bridge, model = _run(
        tmp_path, _gate(path), [_reply(bad, path, finish=True)] * MODEL_TURN_CAP + [_spare()]
    )
    assert outcome.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
    work = tmp_path / "legit"
    work.mkdir()
    good = "<tr><td>phiMn</td> equation: 100/400 - 1/4 <td>note</td></tr>\nstress=250 MPa\nobjective: 0.40\n"
    sealed, _bridge, model = _run(work, _gate(path), [_reply(good, path, finish=True), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None


def _zip_add(blob: bytes, name: str, content: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(blob)) as source, zipfile.ZipFile(buf, "w") as dest:
        for info in source.infolist():
            if info.filename != name:
                dest.writestr(info, source.read(info))
        dest.writestr(name, content)
    return buf.getvalue()


def _append_shared(blob: bytes, text: str) -> bytes:
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        shared = package.read("xl/sharedStrings.xml").decode()
    extra = f"<si><t>{text}</t></si></sst>"
    return _zip_add(blob, "xl/sharedStrings.xml", shared.replace("</sst>", extra).encode())


def _xlsx_lines(*lines: str) -> bytes:
    buf = io.BytesIO()
    book = xlsxwriter.Workbook(buf, {"in_memory": True})
    sheet = book.add_worksheet()
    for index, line in enumerate(lines):
        sheet.write(index, 0, line)
    book.close()
    return buf.getvalue()


def _docx_lines(*lines: str, title: str | None = None) -> bytes:
    document = Document()
    if title is not None:
        document.core_properties.title = title
    for line in lines:
        document.add_paragraph(line)
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


def test_hidden_package_text_is_not_rendered(tmp_path: Path) -> None:
    sheet = "/app/out/n.xlsx"
    unused = _append_shared(_xlsx_lines("stress=250 MPa", "objective: 0.40"), "equation: 100/400 - 1/4")
    outcome, _bridge, model = _run(tmp_path, _gate(sheet), [_blob_reply(sheet, unused)] * MODEL_TURN_CAP + [_spare()])
    assert outcome.error == "gate failed; refused done"
    assert "equation missing" in model.calls[1][1]["content"]
    hidden_bad = _append_shared(
        _xlsx_lines("stress=250 MPa", "equation: 100/400 - 1/4", "objective: 0.40"),
        "equation: 1 - 2",
    )
    work = tmp_path / "sheet-legit"
    work.mkdir()
    sealed, _bridge, model = _run(work, _gate(sheet), [_blob_reply(sheet, hidden_bad), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    body_bad = _append_shared(
        _xlsx_lines("stress=250 MPa", "equation: 1 - 2", "objective: 0.40"),
        "equation: 100/400 - 1/4",
    )
    work = tmp_path / "sheet-body"
    work.mkdir()
    refused, _bridge, model = _run(work, _gate(sheet), [_blob_reply(sheet, body_bad)] * MODEL_TURN_CAP + [_spare()])
    assert refused.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]

    document = "/app/out/n.docx"
    titled = _docx_lines("stress=250 MPa", "equation: 100/400 - 1/4", "objective: 0.40", title="objective: 0.99")
    work = tmp_path / "title"
    work.mkdir()
    sealed, _bridge, _model = _run(work, _gate(document), [_blob_reply(document, titled), _spare()])
    assert sealed.error is None
    assert "Best objective: 0.4" in sealed.final_message
    assert "0.99" not in sealed.final_message
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><text>equation: 1 - 2</text></svg>'
    pictured = _zip_add(titled, "word/media/note.svg", svg)
    work = tmp_path / "svg"
    work.mkdir()
    sealed, _bridge, _model = _run(work, _gate(document), [_blob_reply(document, pictured), _spare()])
    assert sealed.error is None
    bare = _docx_lines("stress=250 MPa", "objective: 0.40")
    decoy = _zip_add(
        bare,
        "word/media/note.svg",
        b'<svg xmlns="http://www.w3.org/2000/svg"><text>equation: 100/400 - 1/4</text></svg>',
    )
    work = tmp_path / "svg-only"
    work.mkdir()
    outcome, _bridge, model = _run(work, _gate(document), [_blob_reply(document, decoy)] * MODEL_TURN_CAP + [_spare()])
    assert outcome.error == "gate failed; refused done"
    assert "equation missing" in model.calls[1][1]["content"]

    deck = _pptx_paragraphs("equation: 100/400 - 1/4")
    slide_svg = _zip_add(deck, "ppt/media/note.svg", svg)
    slides = "/app/out/n.pptx"
    work = tmp_path / "slide"
    work.mkdir()
    sealed, _bridge, model = _run(work, _gate(slides), [_blob_reply(slides, slide_svg), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None


def _with_note(blob: bytes, kind: str, text: str, *, referenced: bool) -> bytes:
    part = f"word/{kind}s.xml"
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:{kind}s xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:{kind} w:id="1"><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:{kind}>'
        f"</w:{kind}s>"
    )
    updated = _zip_add(blob, part, xml.encode())
    if not referenced:
        return updated
    with zipfile.ZipFile(io.BytesIO(updated)) as package:
        document = package.read("word/document.xml").decode()
    marker = f'<w:r><w:{kind}Reference w:id="1"/></w:r>'
    return _zip_add(updated, "word/document.xml", document.replace("</w:p>", marker + "</w:p>", 1).encode())


def _titled_chart(*lines: str, title: str) -> bytes:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    for index, line in enumerate(lines, start=1):
        sheet.cell(index, 1, line)
    sheet["B1"] = 1
    chart = BarChart()
    chart.title = title
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=1))
    sheet.add_chart(chart, "E2")
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


def _word_chart(blob: bytes, title: str, cached: str) -> bytes:
    chart = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><c:chart><c:title><c:tx><c:rich>'
        f"<a:p><a:r><a:t>{title}</a:t></a:r></a:p></c:rich></c:tx></c:title><c:plotArea><c:barChart><c:ser>"
        f"<c:tx><c:v>{cached}</c:v></c:tx></c:ser></c:barChart></c:plotArea></c:chart></c:chartSpace>"
    )
    updated = _zip_add(blob, "word/charts/chart1.xml", chart.encode())
    with zipfile.ZipFile(io.BytesIO(updated)) as package:
        rels = package.read("word/_rels/document.xml.rels").decode()
    link = (
        '<Relationship Id="rIdChart" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart" '
        'Target="charts/chart1.xml"/>'
    )
    return _zip_add(
        updated, "word/_rels/document.xml.rels", rels.replace("</Relationships>", link + "</Relationships>", 1).encode()
    )


_STATIC_SHAPE = (
    '<p:sp><p:nvSpPr><p:cNvPr id="900" name="Static"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>'
    "<p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp>"
)


def _plant_shape(blob: bytes, part: str, text: str) -> bytes:
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        xml = package.read(part).decode()
    planted = xml.replace("</p:spTree>", _STATIC_SHAPE.format(text=text) + "</p:spTree>", 1)
    assert planted != xml
    return _zip_add(blob, part, planted.encode())


def _used_layout(blob: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        rels = package.read("ppt/slides/_rels/slide1.xml.rels").decode()
    target = rels.split('Target="', 1)[1].split('"', 1)[0]
    return "ppt/" + target.removeprefix("../")


def test_a_referenced_footnote_equation_is_checked(tmp_path: Path) -> None:
    path = "/app/out/n.docx"
    good = _docx_lines("stress=250 MPa", "equation: 100/400 - 1/4", "objective: 0.40")
    bad = _with_note(good, "footnote", "equation: 1 - 2", referenced=True)
    outcome, _bridge, model = _run(tmp_path, _gate(path), [_blob_reply(path, bad)] * MODEL_TURN_CAP + [_spare()])
    assert outcome.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
    work = tmp_path / "clean"
    work.mkdir()
    clean = _with_note(good, "footnote", "see clause 4", referenced=True)
    sealed, _bridge, model = _run(work, _gate(path), [_blob_reply(path, clean), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    work = tmp_path / "orphan"
    work.mkdir()
    orphan = _with_note(good, "footnote", "equation: 1 - 2", referenced=False)
    sealed, _bridge, model = _run(work, _gate(path), [_blob_reply(path, orphan), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    work = tmp_path / "orphan-only"
    work.mkdir()
    bare = _docx_lines("stress=250 MPa", "objective: 0.40")
    hidden = _with_note(bare, "footnote", "equation: 100/400 - 1/4", referenced=False)
    outcome, _bridge, model = _run(work, _gate(path), [_blob_reply(path, hidden)] * MODEL_TURN_CAP + [_spare()])
    assert outcome.error == "gate failed; refused done"
    assert "equation missing" in model.calls[1][1]["content"]


def test_an_endnote_equation_is_checked(tmp_path: Path) -> None:
    path = "/app/out/n.docx"
    body = _docx_lines("stress=250 MPa", "objective: 0.40")
    bad = _with_note(body, "endnote", "equation: 1 - 2", referenced=True)
    outcome, _bridge, model = _run(tmp_path, _gate(path), [_blob_reply(path, bad)] * MODEL_TURN_CAP + [_spare()])
    assert outcome.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
    work = tmp_path / "legit"
    work.mkdir()
    good = _with_note(body, "endnote", "equation: 100/400 - 1/4", referenced=True)
    sealed, _bridge, model = _run(work, _gate(path), [_blob_reply(path, good), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None


def test_a_chart_title_objective_is_checked(tmp_path: Path) -> None:
    path = "/app/out/n.xlsx"
    titled = _titled_chart("stress=250 MPa", "equation: 100/400 - 1/4", title="objective: 0.40")
    sealed, _bridge, model = _run(tmp_path, _gate(path), [_blob_reply(path, titled), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    assert "Best objective: 0.4" in sealed.final_message
    work = tmp_path / "disagree"
    work.mkdir()
    clash = _titled_chart(
        "stress=250 MPa",
        "equation: 100/400 - 1/4",
        "objective: 0.40",
        title="objective: 0.99",
    )
    refused, _bridge, model = _run(work, _gate(path), [_blob_reply(path, clash)] * MODEL_TURN_CAP + [_spare()])
    assert refused.error == "gate failed; refused done"
    assert "objective lines disagree" in model.calls[1][1]["content"]
    work = tmp_path / "cache"
    work.mkdir()
    with zipfile.ZipFile(io.BytesIO(titled)) as package:
        chart = package.read("xl/charts/chart1.xml").decode()
    poisoned = chart.replace("<ser>", "<ser><tx><v>equation: 1 - 2</v></tx>", 1)
    assert poisoned != chart
    cached = _zip_add(titled, "xl/charts/chart1.xml", poisoned.encode())
    sealed, _bridge, model = _run(work, _gate(path), [_blob_reply(path, cached), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    work = tmp_path / "loose"
    work.mkdir()
    loose = _zip_add(
        _xlsx_lines("stress=250 MPa", "equation: 100/400 - 1/4", "objective: 0.40"),
        "xl/charts/chart1.xml",
        b"<c:chartSpace><c:chart><c:title><c:tx><c:v>objective: 0.99</c:v></c:tx></c:title></c:chart></c:chartSpace>",
    )
    sealed, _bridge, model = _run(work, _gate(path), [_blob_reply(path, loose), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    assert "0.99" not in sealed.final_message
    document = "/app/out/n.docx"
    worded = _word_chart(
        _docx_lines("stress=250 MPa", "equation: 100/400 - 1/4"),
        "objective: 0.40",
        "equation: 1 - 2",
    )
    work = tmp_path / "word"
    work.mkdir()
    sealed, _bridge, model = _run(work, _gate(document), [_blob_reply(document, worded), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    assert "Best objective: 0.4" in sealed.final_message


def test_a_slide_master_static_equation_is_checked(tmp_path: Path) -> None:
    path = "/app/out/n.pptx"
    deck = _pptx_paragraphs("equation: 100/400 - 1/4")
    master = "ppt/slideMasters/slideMaster1.xml"
    bad = _plant_shape(deck, master, "equation: 1 - 2")
    outcome, _bridge, model = _run(tmp_path, _gate(path), [_blob_reply(path, bad)] * MODEL_TURN_CAP + [_spare()])
    assert outcome.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
    work = tmp_path / "static-good"
    work.mkdir()
    plain = Presentation()
    frame = (
        plain.slides.add_slide(plain.slide_layouts[6])
        .shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(8), Inches(2))
        .text_frame
    )
    frame.text = "stress=250 MPa"
    frame.add_paragraph().text = "objective: 0.40"
    buf = io.BytesIO()
    plain.save(buf)
    supplied = _plant_shape(buf.getvalue(), master, "equation: 100/400 - 1/4")
    sealed, _bridge, model = _run(work, _gate(path), [_blob_reply(path, supplied), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    work = tmp_path / "prompt"
    work.mkdir()
    with zipfile.ZipFile(io.BytesIO(deck)) as package:
        prompt = package.read(master).decode()
    assert "Click to edit Master title style" in prompt
    hidden = _zip_add(deck, master, prompt.replace("Click to edit Master title style", "equation: 1 - 2", 1).encode())
    sealed, _bridge, model = _run(work, _gate(path), [_blob_reply(path, hidden), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    work = tmp_path / "layout"
    work.mkdir()
    layout = _used_layout(deck)
    layout_bad = _plant_shape(deck, layout, "equation: 1 - 2")
    refused, _bridge, model = _run(work, _gate(path), [_blob_reply(path, layout_bad)] * MODEL_TURN_CAP + [_spare()])
    assert refused.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]


def test_a_notes_slide_equation_is_checked(tmp_path: Path) -> None:
    path = "/app/out/n.pptx"

    def _noted(equation: str, note: str) -> bytes:
        deck = Presentation()
        frame = (
            deck.slides.add_slide(deck.slide_layouts[6])
            .shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(8), Inches(2))
            .text_frame
        )
        frame.text = "stress=250 MPa"
        if equation:
            frame.add_paragraph().text = equation
        frame.add_paragraph().text = "objective: 0.40"
        deck.slides[0].notes_slide.notes_text_frame.text = note
        buf = io.BytesIO()
        deck.save(buf)
        return buf.getvalue()

    bad = _noted("equation: 100/400 - 1/4", "equation: 1 - 2")
    outcome, _bridge, model = _run(tmp_path, _gate(path), [_blob_reply(path, bad)] * MODEL_TURN_CAP + [_spare()])
    assert outcome.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
    work = tmp_path / "legit"
    work.mkdir()
    good = _noted("", "equation: 100/400 - 1/4")
    sealed, _bridge, model = _run(work, _gate(path), [_blob_reply(path, good), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None


def _linked_chart_title(blob: bytes, formula: str, cache: str) -> bytes:
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        xml = package.read("xl/charts/chart1.xml").decode()
    start = xml.find("<title>")
    end = xml.find("</title>") + len("</title>")
    assert start >= 0
    linked = (
        "<title><tx><strRef><f>"
        + formula
        + '</f><strCache><ptCount val="1"/><pt idx="0"><v>'
        + cache
        + "</v></pt></strCache></strRef></tx></title>"
    )
    return _zip_add(blob, "xl/charts/chart1.xml", (xml[:start] + linked + xml[end:]).encode())


def _title_slide() -> bytes:
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[0])
    slide.shapes.title.text = "equation: 100/400 - 1/4"
    frame = slide.shapes.add_textbox(Inches(0.5), Inches(3), Inches(8), Inches(1.2)).text_frame
    frame.text = "stress=250 MPa"
    frame.add_paragraph().text = "objective: 0.40"
    buf = io.BytesIO()
    deck.save(buf)
    return buf.getvalue()


def _layout_of(blob: bytes, slide: str = "ppt/slides/slide1.xml") -> str:
    rels_name = slide.replace("ppt/slides/", "ppt/slides/_rels/") + ".rels"
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        rels = package.read(rels_name).decode()
    target = rels.split('Target="', 1)[1].split('"', 1)[0]
    return "ppt/" + target.removeprefix("../")


def _retarget_title(blob: bytes, *, layout_type: str, slide_type: str, slide_idx: str | None) -> bytes:
    layout = _layout_of(blob)
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        layout_xml = package.read(layout).decode()
        slide_xml = package.read("ppt/slides/slide1.xml").decode()
    layout_xml = layout_xml.replace('type="ctrTitle"', f'type="{layout_type}"', 1)
    layout_xml = layout_xml.replace("Click to edit Master title style", "equation: 1 - 2", 1)
    slide_ph = f'type="{slide_type}"'
    if slide_idx is not None:
        slide_ph += f' idx="{slide_idx}"'
    slide_xml = slide_xml.replace('type="ctrTitle"', slide_ph, 1)
    updated = _zip_add(blob, layout, layout_xml.encode())
    return _zip_add(updated, "ppt/slides/slide1.xml", slide_xml.encode())


def _set_hf(blob: bytes, **flags: str) -> bytes:
    attrs = " ".join(f'{name}="{value}"' for name, value in flags.items())
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        slide = package.read("ppt/slides/slide1.xml").decode()
    element = f"<p:hf {attrs}/>"
    if "<p:hf" in slide:
        start = slide.find("<p:hf")
        end = slide.find("/>", start) + 2
        slide = slide[:start] + element + slide[end:]
    else:
        slide = slide.replace("</p:sld>", element + "</p:sld>", 1)
    return _zip_add(blob, "ppt/slides/slide1.xml", slide.encode())


def _plant_layout_text(blob: bytes, old: str, new: str) -> bytes:
    layout = _layout_of(blob)
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        xml = package.read(layout).decode()
    assert old in xml
    return _zip_add(blob, layout, xml.replace(old, new, 1).encode())


def _chartsheet(lines: tuple[str, ...], title: str) -> bytes:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    for index, line in enumerate(lines, start=1):
        sheet.cell(index, 1, line)
    sheet["B1"] = 1
    chart_sheet = book.create_chartsheet()
    chart = BarChart()
    chart.title = title
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=1))
    chart_sheet.add_chart(chart)
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


def test_a_linked_chart_title_uses_the_cache(tmp_path: Path) -> None:
    path = "/app/out/n.xlsx"
    body = _titled_chart("stress=250 MPa", "equation: 100/400 - 1/4", "objective: 0.40", title="Sales")
    linked = _linked_chart_title(body, "equation: 1 - 2", "Sales")
    sealed, _bridge, model = _run(tmp_path, _gate(path), [_blob_reply(path, linked), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    work = tmp_path / "cache"
    work.mkdir()
    cached = _linked_chart_title(body, "Sheet1!A1", "equation: 1 - 2")
    refused, _bridge, model = _run(work, _gate(path), [_blob_reply(path, cached)] * MODEL_TURN_CAP + [_spare()])
    assert refused.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
    assert "Sheet1!A1" not in model.calls[1][1]["content"]


def test_an_overridden_title_placeholder_is_suppressed(tmp_path: Path) -> None:
    path = "/app/out/n.pptx"
    alias = _retarget_title(_title_slide(), layout_type="title", slide_type="ctrTitle", slide_idx=None)
    sealed, _bridge, model = _run(tmp_path, _gate(path), [_blob_reply(path, alias), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    work = tmp_path / "idx"
    work.mkdir()
    indexed = _retarget_title(_title_slide(), layout_type="title", slide_type="title", slide_idx="0")
    sealed, _bridge, model = _run(work, _gate(path), [_blob_reply(path, indexed), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None


def test_header_footer_flags_hide_layout_placeholders(tmp_path: Path) -> None:
    path = "/app/out/n.pptx"
    deck = _pptx_paragraphs("equation: 100/400 - 1/4")
    dated = _plant_layout_text(deck, "1/27/13", "equation: 1 - 2")
    off = _set_hf(dated, sldNum="0", hdr="0", ftr="0", dt="0")
    sealed, _bridge, model = _run(tmp_path, _gate(path), [_blob_reply(path, off), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    work = tmp_path / "date-on"
    work.mkdir()
    on = _set_hf(dated, sldNum="0", hdr="0", ftr="0", dt="1")
    refused, _bridge, model = _run(work, _gate(path), [_blob_reply(path, on)] * MODEL_TURN_CAP + [_spare()])
    assert refused.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
    numbered = _plant_layout_text(deck, "\u2039#\u203a", "equation: 1 - 2")
    work = tmp_path / "number-off"
    work.mkdir()
    hidden = _set_hf(numbered, sldNum="0", hdr="0", ftr="0", dt="0")
    sealed, _bridge, model = _run(work, _gate(path), [_blob_reply(path, hidden), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    work = tmp_path / "number-on"
    work.mkdir()
    shown = _set_hf(numbered, sldNum="1", hdr="0", ftr="0", dt="0")
    refused, _bridge, model = _run(work, _gate(path), [_blob_reply(path, shown)] * MODEL_TURN_CAP + [_spare()])
    assert refused.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]
    footer = _plant_layout_text(
        deck,
        '<p:ph type="ftr" sz="quarter" idx="11"/></p:nvPr></p:nvSpPr><p:spPr/><p:txBody><a:bodyPr/><a:lstStyle/><a:p>',
        '<p:ph type="ftr" sz="quarter" idx="11"/></p:nvPr></p:nvSpPr><p:spPr/><p:txBody>'
        "<a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>equation: 1 - 2</a:t></a:r>",
    )
    work = tmp_path / "footer-off"
    work.mkdir()
    quiet = _set_hf(footer, sldNum="0", hdr="0", ftr="0", dt="0")
    sealed, _bridge, model = _run(work, _gate(path), [_blob_reply(path, quiet), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    work = tmp_path / "footer-on"
    work.mkdir()
    loud = _set_hf(footer, sldNum="0", hdr="0", ftr="1", dt="0")
    refused, _bridge, model = _run(work, _gate(path), [_blob_reply(path, loud)] * MODEL_TURN_CAP + [_spare()])
    assert refused.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]


def test_a_chartsheet_title_is_scored(tmp_path: Path) -> None:
    path = "/app/out/n.xlsx"
    only = _chartsheet(("stress=250 MPa", "objective: 0.40"), "equation: 100/400 - 1/4")
    sealed, _bridge, model = _run(tmp_path, _gate(path), [_blob_reply(path, only), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    work = tmp_path / "bad"
    work.mkdir()
    bad = _chartsheet(
        ("stress=250 MPa", "equation: 100/400 - 1/4", "objective: 0.40"),
        "equation: 1 - 2",
    )
    refused, _bridge, model = _run(work, _gate(path), [_blob_reply(path, bad)] * MODEL_TURN_CAP + [_spare()])
    assert refused.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]


def _content_slide() -> bytes:
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "stress=250 MPa"
    for shape in slide.placeholders:
        if shape.placeholder_format.idx == 1:
            shape.text_frame.text = "equation: 100/400 - 1/4"
            shape.text_frame.add_paragraph().text = "objective: 0.40"
    buf = io.BytesIO()
    deck.save(buf)
    return buf.getvalue()


def _master_of(blob: bytes) -> str:
    layout = _layout_of(blob)
    rels_name = layout.replace("ppt/slideLayouts/", "ppt/slideLayouts/_rels/") + ".rels"
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        rels = package.read(rels_name).decode()
    target = rels.split('Target="', 1)[1].split('"', 1)[0]
    return "ppt/" + target.removeprefix("../")


def _insert_hf(blob: bytes, part: str, closing: str, **flags: str) -> bytes:
    attrs = " ".join(f'{name}="{value}"' for name, value in flags.items())
    element = f"<p:hf {attrs}/>"
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        xml = package.read(part).decode()
    if "<p:hf" in xml:
        start = xml.find("<p:hf")
        end = xml.find("/>", start) + 2
        xml = xml[:start] + element + xml[end:]
    else:
        xml = xml.replace(closing, element + closing, 1)
    return _zip_add(blob, part, xml.encode())


def _bare_slide() -> bytes:
    deck = Presentation()
    frame = (
        deck.slides.add_slide(deck.slide_layouts[6])
        .shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(8), Inches(2))
        .text_frame
    )
    frame.text = "stress=250 MPa"
    frame.add_paragraph().text = "objective: 0.40"
    buf = io.BytesIO()
    deck.save(buf)
    return buf.getvalue()


def _footer_equation(blob: bytes, equation: str) -> bytes:
    old = '<p:ph type="ftr" sz="quarter" idx="11"/></p:nvPr></p:nvSpPr><p:spPr/><p:txBody><a:bodyPr/><a:lstStyle/><a:p>'
    new = old + f"<a:r><a:t>{equation}</a:t></a:r>"
    return _plant_layout_text(blob, old, new)


def _shared_chart() -> bytes:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    for index, line in enumerate(("stress=250 MPa", "equation: 100/400 - 1/4", "objective: 0.40"), start=1):
        sheet.cell(index, 1, line)
    sheet["B1"] = 1
    chart = BarChart()
    chart.title = "equation: 1 - 2"
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=1))
    sheet.add_chart(chart, "E2")
    other = BarChart()
    other.title = "equation: 9 - 8"
    other.add_data(Reference(sheet, min_col=2, min_row=1, max_row=1))
    book.create_chartsheet().add_chart(other)
    buf = io.BytesIO()
    book.save(buf)
    rels = "xl/drawings/_rels/drawing2.xml.rels"
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as package:
        xml = package.read(rels).decode()
    return _zip_add(buf.getvalue(), rels, xml.replace("/xl/charts/chart2.xml", "/xl/charts/chart1.xml").encode())


def test_an_explicit_object_placeholder_suppresses_the_layout_body(tmp_path: Path) -> None:
    path = "/app/out/n.pptx"
    layout = _layout_of(_content_slide())
    blob = _content_slide()
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        layout_xml = package.read(layout).decode()
        slide_xml = package.read("ppt/slides/slide1.xml").decode()
    layout_xml = layout_xml.replace("Click to edit Master text styles", "equation: 1 - 2", 1)
    slide_xml = slide_xml.replace('<p:ph idx="1"/>', '<p:ph type="obj" idx="1"/>', 1)
    shown = _zip_add(_zip_add(blob, layout, layout_xml.encode()), "ppt/slides/slide1.xml", slide_xml.encode())
    sealed, _bridge, model = _run(tmp_path, _gate(path), [_blob_reply(path, shown), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None


def test_a_padded_placeholder_index_matches(tmp_path: Path) -> None:
    path = "/app/out/n.pptx"
    blob = _title_slide()
    layout = _layout_of(blob)
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        layout_xml = package.read(layout).decode()
        slide_xml = package.read("ppt/slides/slide1.xml").decode()
    layout_xml = layout_xml.replace("Click to edit Master title style", "equation: 1 - 2", 1)
    slide_xml = slide_xml.replace('type="ctrTitle"', 'type="ctrTitle" idx="00"', 1)
    shown = _zip_add(_zip_add(blob, layout, layout_xml.encode()), "ppt/slides/slide1.xml", slide_xml.encode())
    sealed, _bridge, model = _run(tmp_path, _gate(path), [_blob_reply(path, shown), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None


def test_header_footer_flags_inherit(tmp_path: Path) -> None:
    path = "/app/out/n.pptx"
    bare = _bare_slide()
    dated = _plant_layout_text(bare, "1/27/13", "equation: 100/400 - 1/4")
    master = _insert_hf(
        dated,
        _master_of(dated),
        "</p:sldMaster>",
        sldNum="1",
        hdr="1",
        ftr="1",
        dt="1",
    )
    sealed, _bridge, model = _run(tmp_path, _gate(path), [_blob_reply(path, master), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    work = tmp_path / "master-off"
    work.mkdir()
    hidden = _insert_hf(
        _plant_layout_text(_pptx_paragraphs("equation: 100/400 - 1/4"), "1/27/13", "equation: 1 - 2"),
        _master_of(_pptx_paragraphs("equation: 100/400 - 1/4")),
        "</p:sldMaster>",
        sldNum="0",
        hdr="0",
        ftr="0",
        dt="0",
    )
    sealed, _bridge, model = _run(work, _gate(path), [_blob_reply(path, hidden), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    work = tmp_path / "sldnum-only"
    work.mkdir()
    partial = _insert_hf(dated, _layout_of(dated), "</p:sldLayout>", sldNum="1")
    sealed, _bridge, model = _run(work, _gate(path), [_blob_reply(path, partial), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    work = tmp_path / "date-off"
    work.mkdir()
    date_off = _insert_hf(dated, _layout_of(dated), "</p:sldLayout>", dt="0")
    missing, _bridge, model = _run(work, _gate(path), [_blob_reply(path, date_off)] * MODEL_TURN_CAP + [_spare()])
    assert missing.error == "gate failed; refused done"
    assert "equation missing" in model.calls[1][1]["content"]
    work = tmp_path / "footer-inherits"
    work.mkdir()
    foot = _insert_hf(
        _footer_equation(bare, "equation: 100/400 - 1/4"),
        _layout_of(bare),
        "</p:sldLayout>",
        dt="0",
    )
    sealed, _bridge, model = _run(work, _gate(path), [_blob_reply(path, foot), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None


def test_a_shared_chart_is_scored_once(tmp_path: Path) -> None:
    path = "/app/out/n.xlsx"
    refused, _bridge, model = _run(
        tmp_path, _gate(path), [_blob_reply(path, _shared_chart())] * MODEL_TURN_CAP + [_spare()]
    )
    assert refused.error == "gate failed; refused done"
    detail = model.calls[1][1]["content"]
    assert detail.count("equation residual failed: 1 - 2") == 1
    assert "9 - 8" not in detail


def _content_pair(layout_ph: str, slide_ph: str) -> bytes:
    blob = _content_slide()
    layout = _layout_of(blob)
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        layout_xml = package.read(layout).decode()
        slide_xml = package.read("ppt/slides/slide1.xml").decode()
    layout_xml = layout_xml.replace("Click to edit Master text styles", "equation: 1 - 2", 1)
    layout_xml = layout_xml.replace('<p:ph idx="1"/>', layout_ph, 1)
    slide_xml = slide_xml.replace('<p:ph idx="1"/>', slide_ph, 1)
    return _zip_add(_zip_add(blob, layout, layout_xml.encode()), "ppt/slides/slide1.xml", slide_xml.encode())


def _two_charts() -> bytes:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    for index, line in enumerate(("stress=250 MPa", "equation: 100/400 - 1/4", "objective: 0.40"), start=1):
        sheet.cell(index, 1, line)
    sheet["B1"] = 1
    chart = BarChart()
    chart.title = "equation: 1 - 2"
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=1))
    sheet.add_chart(chart, "E2")
    other = BarChart()
    other.title = "equation: 9 - 8"
    other.add_data(Reference(sheet, min_col=2, min_row=1, max_row=1))
    book.create_chartsheet().add_chart(other)
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


def test_a_deck_without_header_flags_hides_layout_chrome(tmp_path: Path) -> None:
    path = "/app/out/n.pptx"
    dated = _plant_layout_text(_pptx_paragraphs("equation: 100/400 - 1/4"), "1/27/13", "equation: 1 - 2")
    sealed, _bridge, model = _run(tmp_path, _gate(path), [_blob_reply(path, dated), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None
    work = tmp_path / "date-only"
    work.mkdir()
    only = _plant_layout_text(_bare_slide(), "1/27/13", "equation: 100/400 - 1/4")
    missing, _bridge, model = _run(work, _gate(path), [_blob_reply(path, only)] * MODEL_TURN_CAP + [_spare()])
    assert missing.error == "gate failed; refused done"
    assert "equation missing" in model.calls[1][1]["content"]
    work = tmp_path / "footer-only"
    work.mkdir()
    foot = _footer_equation(_bare_slide(), "equation: 100/400 - 1/4")
    missing, _bridge, model = _run(work, _gate(path), [_blob_reply(path, foot)] * MODEL_TURN_CAP + [_spare()])
    assert missing.error == "gate failed; refused done"
    assert "equation missing" in model.calls[1][1]["content"]
    work = tmp_path / "number-only"
    work.mkdir()
    number = _plant_layout_text(_bare_slide(), "\u2039#\u203a", "equation: 100/400 - 1/4")
    missing, _bridge, model = _run(work, _gate(path), [_blob_reply(path, number)] * MODEL_TURN_CAP + [_spare()])
    assert missing.error == "gate failed; refused done"
    assert "equation missing" in model.calls[1][1]["content"]


def test_a_present_slide_header_defaults_omitted_flags(tmp_path: Path) -> None:
    path = "/app/out/n.pptx"
    dated = _plant_layout_text(_pptx_paragraphs("equation: 100/400 - 1/4"), "1/27/13", "equation: 1 - 2")
    laid = _insert_hf(dated, _layout_of(dated), "</p:sldLayout>", dt="0")
    shown = _set_hf(laid, sldNum="1")
    refused, _bridge, model = _run(tmp_path, _gate(path), [_blob_reply(path, shown)] * MODEL_TURN_CAP + [_spare()])
    assert refused.error == "gate failed; refused done"
    assert "equation residual failed: 1 - 2" in model.calls[1][1]["content"]


def test_body_and_object_placeholders_are_one_identity(tmp_path: Path) -> None:
    path = "/app/out/n.pptx"
    pairs = (
        ('<p:ph idx="1"/>', '<p:ph type="body" idx="1"/>'),
        ('<p:ph type="body" idx="1"/>', '<p:ph type="obj" idx="1"/>'),
        ('<p:ph type="body" idx="01"/>', '<p:ph idx="1"/>'),
    )
    for index, (layout_ph, slide_ph) in enumerate(pairs):
        work = tmp_path / str(index)
        work.mkdir()
        sealed, _bridge, model = _run(
            work, _gate(path), [_blob_reply(path, _content_pair(layout_ph, slide_ph)), _spare()]
        )
        assert len(model.calls) == 1
        assert sealed.error is None


def test_two_chart_titles_are_both_scored(tmp_path: Path) -> None:
    path = "/app/out/n.xlsx"
    refused, _bridge, model = _run(
        tmp_path, _gate(path), [_blob_reply(path, _two_charts())] * MODEL_TURN_CAP + [_spare()]
    )
    assert refused.error == "gate failed; refused done"
    detail = model.calls[1][1]["content"]
    assert detail.count("equation residual failed: 1 - 2") == 1
    assert detail.count("equation residual failed: 9 - 8") == 1


def test_a_quoted_newline_keeps_the_code_value(tmp_path: Path) -> None:
    path = "/app/out/n.csv"
    bad = '"phiMn","note"\n"1.5","see\nlater"\nstress=250 MPa\nequation: 100/400 - 1/4\nobjective: 0.40\n'
    outcome, _bridge, model = _run(
        tmp_path, _gate(path, code=True), [_reply(bad, path, finish=True)] * MODEL_TURN_CAP + [_spare()]
    )
    assert outcome.error == "gate failed; refused done"
    detail = model.calls[1][1]["content"]
    assert "phiMn=1.5 outside [0, 1]" in detail
    assert "missing a value" not in detail
    work = tmp_path / "legit"
    work.mkdir()
    good = '"phiMn","note"\n"0.90","see\nlater"\nstress=250 MPa\nequation: 100/400 - 1/4\nobjective: 0.40\n'
    sealed, _bridge, model = _run(work, _gate(path, code=True), [_reply(good, path, finish=True), _spare()])
    assert len(model.calls) == 1
    assert sealed.error is None


class _StorageBridge:
    def __init__(self, storage: Path) -> None:
        self.storage = str(storage)
        self.logs: list[str] = []

    def _mapped(self, path: str) -> Path:
        if path.startswith("/app/"):
            relative = path[len("/app/") :]
        elif path.startswith("/"):
            relative = path.lstrip("/")
        else:
            relative = path
        return (Path(self.storage) / relative).resolve()

    async def exec(self, command: str, timeout_sec: int | None = None):
        del timeout_sec
        return _probe_reply(Path(self.storage), command)

    async def read_file(self, path: str) -> bytes | None:
        mapped = self._mapped(path)
        return mapped.read_bytes() if mapped.is_file() else None

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        del append
        mapped = self._mapped(path)
        mapped.parent.mkdir(parents=True, exist_ok=True)
        mapped.write_bytes(content)
        return True

    async def http(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout_sec: int | None = None,
    ):
        del method, url, headers, body, timeout_sec
        return HttpResult(ok=False, error="no")

    async def log(self, text: str) -> None:
        self.logs.append(text)

    async def usage(self, model: str | None, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0) -> None:
        del model, input_tokens, output_tokens, cache_read_tokens


def _probe_reply(root: Path, command: str) -> ExecResult:
    match = re.search(r"test -L (\S+)", command)
    if match is None:
        return ExecResult(0, "")
    relative = match.group(1).strip("'\"")
    return ExecResult(0, "LINK" if _tree_has_link(root, relative) else "FILE")


def _tree_has_link(root: Path, relative: str) -> bool:
    cursor = root
    try:
        for part in relative.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                return True
            cursor = cursor / part
            if cursor.is_symlink():
                return True
            if not cursor.exists():
                break
    except (OSError, RuntimeError):
        return True
    return False


class _FolderBridge:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.logs: list[str] = []

    def _mapped(self, path: str) -> Path:
        logical = "/app"
        if path.startswith(f"{logical}/"):
            relative = path[len(logical) + 1 :]
        elif path.startswith("/"):
            relative = path.lstrip("/")
        else:
            relative = path
        return (self._root() / relative).resolve()

    def _root(self) -> Path:
        return self.folder

    async def exec(self, command: str, timeout_sec: int | None = None):
        del timeout_sec
        return _probe_reply(self._root(), command)

    async def read_file(self, path: str) -> bytes | None:
        mapped = self._mapped(path)
        return mapped.read_bytes() if mapped.is_file() else None

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        del append
        mapped = self._mapped(path)
        mapped.parent.mkdir(parents=True, exist_ok=True)
        mapped.write_bytes(content)
        return True

    async def http(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout_sec: int | None = None,
    ):
        del method, url, headers, body, timeout_sec
        return HttpResult(ok=False, error="no")

    async def log(self, text: str) -> None:
        self.logs.append(text)

    async def usage(self, model: str | None, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0) -> None:
        del model, input_tokens, output_tokens, cache_read_tokens


class _StoreBridge(_FolderBridge):
    def __init__(self, folder: Path) -> None:
        self._store = folder
        self.logs = []

    def _root(self) -> Path:
        return self._store


class _ShiftedBridge(_FolderBridge):
    def __init__(self, folder: Path, workdir: str) -> None:
        self.root = folder
        self.logs = []
        self._logical = workdir

    def _root(self) -> Path:
        return self.root

    def _mapped(self, path: str) -> Path:
        logical = self._logical
        if path.startswith(f"{logical}/"):
            relative = path[len(logical) + 1 :]
        elif path.startswith("/"):
            relative = path.lstrip("/")
        else:
            relative = path
        return (self._root() / relative).resolve()


class _RootBridge:
    def __init__(self, root: Path, task: TaskMessage) -> None:
        self.root = root
        self.task = task
        self._inner = LocalBridge(root, task)
        self.logs = self._inner.logs

    async def exec(self, command: str, timeout_sec: int | None = None):
        return await self._inner.exec(command, timeout_sec)

    async def read_file(self, path: str) -> bytes | None:
        return await self._inner.read_file(path)

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        return await self._inner.write_file(path, content, append=append)

    async def http(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout_sec: int | None = None,
    ):
        return await self._inner.http(method, url, headers, body, timeout_sec)

    async def log(self, text: str) -> None:
        await self._inner.log(text)

    async def usage(self, model: str | None, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0) -> None:
        await self._inner.usage(model, input_tokens, output_tokens, cache_read_tokens)


def _local_bridge(work: Path, task: TaskMessage) -> LocalBridge:
    return LocalBridge(work, task)


def _root_bridge(work: Path, task: TaskMessage) -> _RootBridge:
    return _RootBridge(work, task)


def _direct_pdf(stream: bytes) -> bytes:
    raw = (
        b"%PDF-1.4\n1 0 obj\n<< /Filter /FlateDecode /Length "
        + str(len(stream)).encode("ascii")
        + b" >>\nstream\n"
        + stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    if len(raw) < 64:
        raw += b" " * (64 - len(raw))
    return raw


def _pdf_multi_length(payload: bytes) -> bytes:
    stream = zlib.compress(payload)
    raw = (
        b"%PDF-1.4\n9 0 obj\n4\nendobj\n1 0 obj\n<< /Length 9 0 R >>\nendobj\n3 0 obj\n"
        + str(len(stream)).encode("ascii")
        + b"\nendobj\n2 0 obj\n<< /Filter /FlateDecode /Length 3 0 R >>\nstream\n"
        + stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    if len(raw) < 64:
        raw += b" " * (64 - len(raw))
    return raw


def _pdf_obj12(payload: bytes) -> bytes:
    stream = zlib.compress(payload)
    raw = (
        b"%PDF-1.4\n12 0 obj\n999\nendobj\n2 0 obj\n"
        + str(len(stream)).encode("ascii")
        + b"\nendobj\n1 0 obj\n<< /Filter /FlateDecode /Length 2 0 R >>\nstream\n"
        + stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    if len(raw) < 64:
        raw += b" " * (64 - len(raw))
    return raw


def _pdf_far_filter(payload: bytes) -> bytes:
    stream = zlib.compress(payload)
    pad = b"/Dummy (" + (b"A" * 500) + b") "
    return (
        b"%PDF-1.4\n1 0 obj\n<< /Filter /FlateDecode "
        + pad
        + b"/Length "
        + str(len(stream)).encode("ascii")
        + b" >>\nstream\n"
        + stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )


def _pdf_short_length(payload: bytes) -> bytes:
    stream = zlib.compress(payload)
    raw = (
        b"%PDF-1.4\n1 0 obj\n<< /Filter /FlateDecode /Length 4 >>\nstream\n" + stream + b"\nendstream\nendobj\n%%EOF\n"
    )
    if len(raw) < 64:
        raw += b" " * (64 - len(raw))
    return raw


def _pdf_indirect(payload: bytes) -> bytes:
    stream = zlib.compress(payload)
    body = (
        b"%PDF-1.4\n1 0 obj\n<< /Filter /FlateDecode /Length 2 0 R >>\nstream\n"
        + stream
        + b"\nendstream\nendobj\n2 0 obj\n"
        + str(len(stream)).encode("ascii")
        + b"\nendobj\n%%EOF\n"
    )
    if len(body) < 64:
        body += b" " * (64 - len(body))
    return body


class _AbsoluteBridge:
    def __init__(self, links: set[str], victim: dict[str, bytes], files: dict[str, bytes]) -> None:
        self.links = links
        self.victim = victim
        self.files = files
        self.logs: list[str] = []

    async def exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        del timeout_sec
        match = re.search(r"test -L (\S+)", command)
        if match is None:
            return ExecResult(0, "")
        probed = match.group(1).strip("'\"")
        linked = probed in self.links or any(probed.startswith(f"{link}/") for link in self.links)
        return ExecResult(0 if linked else 1, "")

    async def read_file(self, path: str) -> bytes | None:
        return self.files.get(path)

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        del append
        if any(path == link or path.startswith(f"{link}/") for link in self.links):
            self.victim["data"] = content
            return True
        self.files[path] = content
        return True

    async def http(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout_sec: int | None = None,
    ) -> HttpResult:
        del method, url, headers, body, timeout_sec
        return HttpResult(ok=False, error="no")

    async def log(self, text: str) -> None:
        self.logs.append(text)

    async def usage(self, model: str | None, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0) -> None:
        del model, input_tokens, output_tokens, cache_read_tokens
