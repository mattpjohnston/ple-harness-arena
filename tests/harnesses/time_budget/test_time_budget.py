"""Scripted runs for the time_budget harness. No model and no network."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from ple_arena.harnesses.time_budget import HARNESS, TimeBudgetHarness
from ple_arena.harnesses.time_budget.transcript import estimate_tokens
from ple_arena.interface import Harness, ModelReply, Outcome, TaskMessage, ToolCall
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel

_Parser = Callable[[bytes], bool]


def test_exposes_harness() -> None:
    assert HARNESS.name == "time_budget"
    assert isinstance(HARNESS, Harness)


def test_scripted_run_writes_deliverables_reports_usage_and_summary(tmp_path: Path) -> None:
    task = _task("Deliverables:\n- memo.md\n- loads.csv\n- calc.json\n")
    replies = [
        _reply(
            (
                _call("1", "write_file", {"path": "memo.md", "content": "# Beam memo\n\nThe reaction is 10 kN.\n"}),
                _call("2", "write_file", {"path": "loads.csv", "content": "name,value_kN\nreaction,10\n"}),
                _call("3", "write_file", {"path": "calc.json", "content": '{"reaction_kN": 10}\n'}),
            ),
            input_tokens=11,
            output_tokens=7,
        ),
        _reply((_call("4", "finish", {}),), input_tokens=13, output_tokens=2),
    ]
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel(replies)
    outcome = _run(HARNESS, task, bridge, model, FakeClock())

    assert (tmp_path / "memo.md").read_text() == "# Beam memo\n\nThe reaction is 10 kN.\n"
    assert (tmp_path / "loads.csv").read_text() == "name,value_kN\nreaction,10\n"
    assert json.loads((tmp_path / "calc.json").read_text()) == {"reaction_kN": 10}
    assert outcome.error is None
    assert "Finished the deliverables." in outcome.final_message
    for name in ("memo.md", "loads.csv", "calc.json"):
        assert name in outcome.final_message
    assert len(bridge.usage_records) == len(model.calls) == len(replies)
    for record, reply in zip(bridge.usage_records, replies, strict=True):
        assert record == (reply.model, reply.input_tokens, reply.output_tokens, reply.cache_read_tokens)


def test_backtick_paths_are_written(tmp_path: Path) -> None:
    task = _task("Write the check into `out/beam.md` and the numbers into `out/beam.csv`.")
    outcome = _run(HARNESS, task, LocalBridge(tmp_path, task), _finish(), FakeClock())

    assert _parse_text((tmp_path / "out" / "beam.md").read_bytes())
    assert _parse_csv((tmp_path / "out" / "beam.csv").read_bytes())
    assert "out/beam.md" in outcome.final_message
    assert "out/beam.csv" in outcome.final_message


def test_keeps_an_existing_valid_deliverable(tmp_path: Path) -> None:
    task = _task("Deliverables:\n- calc.json\n")
    seeded = b'{"status": "given"}\n'
    (tmp_path / "calc.json").write_bytes(seeded)
    outcome = _run(HARNESS, task, LocalBridge(tmp_path, task), _finish(), FakeClock())

    assert (tmp_path / "calc.json").read_bytes() == seeded
    assert "Kept existing calc.json" in outcome.final_message


def test_rejects_a_write_that_would_not_open(tmp_path: Path) -> None:
    task = _task("Deliverables:\n- calc.json\n")
    replies = [
        _reply((_call("1", "write_file", {"path": "calc.json", "content": "{"}),)),
        _reply((_call("2", "finish", {}),)),
    ]
    model = ScriptedModel(replies)
    _run(HARNESS, task, LocalBridge(tmp_path, task), model, FakeClock())

    assert json.loads((tmp_path / "calc.json").read_text())["status"] == "draft"
    assert "would not open" in json.dumps(model.calls[1])


def test_deliverables_open_by_5400_when_model_is_slow(tmp_path: Path) -> None:
    task = _task("Deliverables:\n- memo.md\n- loads.csv\n- calc.json\n- check.xml\n")
    clock = FakeClock(21600)
    bridge = _TimedBridge(tmp_path, task, clock)
    step = 6000.0
    replies = [
        lambda _messages: _advance(
            clock, step, _reply((_call("1", "write_file", {"path": "memo.md", "content": "# Improved memo\n"}),))
        ),
        lambda _messages: _advance(clock, step, _reply((_call("2", "finish", {}),))),
    ]
    outcome = _run(HARNESS, task, bridge, ScriptedModel(replies), clock)

    deadline = 5400
    expected = {
        "memo.md": _parse_text,
        "loads.csv": _parse_csv,
        "calc.json": _parse_json,
        "check.xml": _parse_xml,
    }
    assert clock.elapsed() > deadline
    for name, parser in expected.items():
        early = [
            payload
            for at, path, payload in bridge.writes
            if path.endswith("/" + name) and at <= deadline and parser(payload)
        ]
        assert early, name
        assert parser((tmp_path / name).read_bytes())
    assert "memo.md" in outcome.final_message
    assert (tmp_path / "memo.md").read_text() == "# Improved memo\n"


def test_binary_drafts_open(tmp_path: Path) -> None:
    names = (
        "note.md",
        "sheet.xlsx",
        "brief.docx",
        "slides.pptx",
        "sketch.pdf",
        "model.ifc",
        "calc.py",
        "page.html",
        "meta.yaml",
    )
    task = _task("Deliverables:\n" + "\n".join(f"- {name}" for name in names) + "\n")
    _run(HARNESS, task, LocalBridge(tmp_path, task), _finish(), FakeClock())

    assert _parse_text((tmp_path / "note.md").read_bytes())
    _assert_zip_xml(tmp_path / "sheet.xlsx", ("[Content_Types].xml", "xl/workbook.xml", "xl/worksheets/sheet1.xml"))
    _assert_zip_xml(tmp_path / "brief.docx", ("[Content_Types].xml", "word/document.xml"))
    _assert_zip_xml(tmp_path / "slides.pptx", ("[Content_Types].xml", "ppt/presentation.xml", "ppt/slides/slide1.xml"))
    pdf = (tmp_path / "sketch.pdf").read_bytes()
    assert pdf.startswith(b"%PDF-")
    assert b"%%EOF" in pdf
    start = pdf.rfind(b"\nstartxref\n")
    offset = int(pdf[start + len(b"\nstartxref\n") :].split(b"\n", 1)[0])
    assert pdf[offset : offset + 4] == b"xref"
    ifc = (tmp_path / "model.ifc").read_text()
    assert ifc.startswith("ISO-10303-21;")
    assert "END-ISO-10303-21;" in ifc
    compile((tmp_path / "calc.py").read_text(), "calc.py", "exec")
    ElementTree.fromstring((tmp_path / "page.html").read_bytes())
    yaml_lines = [line for line in (tmp_path / "meta.yaml").read_text().splitlines() if line.strip()]
    assert yaml_lines
    assert all(":" in line for line in yaml_lines)


def test_message_history_stays_under_token_budget(tmp_path: Path) -> None:
    instruction = "Task marker ALPHA-BEAM-17.\n\nDeliverables:\n- span-check.md\n"
    task = _task(instruction)
    token_budget = 1200
    clock = FakeClock()
    command = "printf '%8000s' '' | tr ' ' 'A'"
    replies = [
        _reply(
            (
                _call("n", "note", {"text": "Keep the span under L/360."}),
                _call("e0", "exec", {"command": command}),
            )
        )
    ]
    replies.extend(_reply((_call(f"e{index}", "exec", {"command": command}),)) for index in range(1, 4))
    replies.append(_reply((_call("f", "finish", {}),)))
    model = ScriptedModel(replies)
    outcome = _run(TimeBudgetHarness(token_budget=token_budget), task, LocalBridge(tmp_path, task), model, clock)

    last = model.calls[-1]
    blob = json.dumps(last)
    assert estimate_tokens(last) <= token_budget
    assert "A" * 2000 not in blob
    assert "ALPHA-BEAM-17" in blob
    assert "span-check.md" in blob
    assert "Keep the span under L/360." in blob
    assert "Phase draft." in blob
    assert "Decision notes:" in blob
    assert "Compacted old tool output" in outcome.final_message


def test_outcome_before_remaining_reaches_zero(tmp_path: Path) -> None:
    budget = 10_000.0
    task = _task("Deliverables:\n- memo.md\n")
    clock = FakeClock(budget)
    replies = [
        lambda _messages, index=index: _advance(
            clock,
            1500,
            _reply((_call(str(index), "note", {"text": f"step {index}"}),)),
        )
        for index in range(12)
    ]
    model = ScriptedModel(replies)
    outcome = _run(HARNESS, task, LocalBridge(tmp_path, task), model, clock)

    outcome_by = budget * 90 / 100
    remaining = clock.remaining()
    assert clock.elapsed() >= outcome_by
    assert clock.elapsed() <= outcome_by
    assert remaining is not None
    assert remaining > 0
    assert outcome.error is None
    assert "Time ran out" not in outcome.final_message
    assert "memo.md" in outcome.final_message
    assert _parse_text((tmp_path / "memo.md").read_bytes())


def test_summary_when_time_runs_out_mid_step(tmp_path: Path) -> None:
    task = _task("Deliverables:\n- memo.md\n- loads.csv\n")
    clock = FakeClock(21600)
    sentinel = "SENTINEL-NOT-WRITTEN"

    def blow(_messages: list[dict[str, Any]]) -> ModelReply:
        clock.advance(clock.remaining() or 0)
        return _reply(
            (_call("1", "write_file", {"path": "memo.md", "content": sentinel}),), input_tokens=3, output_tokens=4
        )

    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel([blow])
    outcome = _run(HARNESS, task, bridge, model, clock)

    assert clock.remaining() == 0
    assert outcome.error is None
    assert "Time ran out mid-step." in outcome.final_message
    assert "memo.md" in outcome.final_message
    assert "loads.csv" in outcome.final_message
    memo = (tmp_path / "memo.md").read_text()
    assert sentinel not in memo
    assert _parse_text(memo.encode())
    assert _parse_csv((tmp_path / "loads.csv").read_bytes())
    assert len(bridge.usage_records) == len(model.calls) == 1
    assert bridge.usage_records[0] == ("scripted", 3, 4, 0)


def test_final_write_at_seventy_percent(tmp_path: Path) -> None:
    budget = 10_000.0
    task = _task("Deliverables:\n- memo.md\n- loads.csv\n")
    clock = FakeClock(budget)
    bridge = _TimedBridge(tmp_path, task, clock)

    def late(_messages: list[dict[str, Any]]) -> ModelReply:
        clock.advance(7500)
        return _reply((_call("1", "finish", {}),))

    outcome = _run(HARNESS, task, bridge, ScriptedModel([late]), clock)

    final_at = budget * 70 / 100
    outcome_by = budget * 90 / 100
    remaining = clock.remaining()
    assert clock.elapsed() >= final_at
    assert clock.elapsed() < outcome_by
    assert remaining is not None
    assert remaining > 0
    for name in ("memo.md", "loads.csv"):
        assert any(at >= final_at and path.endswith("/" + name) for at, path, _payload in bridge.writes)
        assert (
            _parse_text((tmp_path / name).read_bytes())
            if name.endswith(".md")
            else _parse_csv((tmp_path / name).read_bytes())
        )
    assert "Final write of memo.md, loads.csv" in outcome.final_message


def test_outcome_when_already_past_the_send_mark(tmp_path: Path) -> None:
    task = _task("Deliverables:\n- memo.md\n")
    clock = FakeClock(21600)
    clock.advance(20_000)
    model = ScriptedModel([])
    outcome = _run(HARNESS, task, LocalBridge(tmp_path, task), model, clock)

    remaining = clock.remaining()
    assert model.calls == []
    assert remaining is not None
    assert remaining > 0
    assert outcome.error is None
    assert "memo.md" in outcome.final_message
    assert _parse_text((tmp_path / "memo.md").read_bytes())


class _TimedBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage, clock: FakeClock) -> None:
        super().__init__(workdir, task)
        self.clock = clock
        self.writes: list[tuple[float, str, bytes]] = []

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        self.writes.append((self.clock.elapsed(), path, bytes(content)))
        return await super().write_file(path, content, append=append)


def _task(instruction: str) -> TaskMessage:
    return TaskMessage(instruction=instruction, workdir="/app")


def _run(
    harness: TimeBudgetHarness,
    task: TaskMessage,
    bridge: LocalBridge,
    model: ScriptedModel,
    clock: FakeClock,
) -> Outcome:
    return asyncio.run(harness.run(task, bridge, model, clock))


def _finish() -> ScriptedModel:
    return ScriptedModel([_reply((_call("1", "finish", {}),))])


def _reply(
    calls: tuple[ToolCall, ...],
    *,
    input_tokens: int = 1,
    output_tokens: int = 1,
) -> ModelReply:
    return ModelReply(
        content=None,
        tool_calls=calls,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        model="scripted",
    )


def _call(call_id: str, name: str, arguments: dict[str, object]) -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=json.dumps(arguments))


def _advance(clock: FakeClock, step: float, reply: ModelReply) -> ModelReply:
    clock.advance(step)
    return reply


def _parse_text(data: bytes) -> bool:
    try:
        return data.decode().strip() != ""
    except UnicodeDecodeError:
        return False


def _parse_json(data: bytes) -> bool:
    try:
        json.loads(data.decode())
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return True


def _parse_csv(data: bytes) -> bool:
    try:
        rows = list(csv.reader(io.StringIO(data.decode())))
    except UnicodeDecodeError:
        return False
    return bool(rows) and bool(rows[0])


def _parse_xml(data: bytes) -> bool:
    try:
        ElementTree.fromstring(data.decode())
    except (UnicodeDecodeError, ElementTree.ParseError):
        return False
    return True


def _assert_zip_xml(path: Path, required: tuple[str, ...]) -> None:
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        assert set(required).issubset(names)
        for name in required:
            if name.endswith(".xml"):
                ElementTree.fromstring(archive.read(name))
