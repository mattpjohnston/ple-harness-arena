"""Regression tests for the PR 11 review. Each test names the finding it locks."""

from __future__ import annotations

import asyncio
import io
import json
import threading
import zipfile
from pathlib import Path
from typing import Any

from ple_arena.harnesses.grok_hybrid import HARNESS
from ple_arena.harnesses.grok_hybrid.catalogue import CatalogueTool, prune_catalogue, search_hits
from ple_arena.harnesses.grok_hybrid.checkpoint import BaselineCheckpoint
from ple_arena.harnesses.grok_hybrid.cross_check import cross_check_applies, deliverable_paths, run_cross_check
from ple_arena.harnesses.grok_hybrid.gate import _pin_search
from ple_arena.harnesses.grok_hybrid.heartbeat import (
    ABANDON_SEC,
    CANCEL_FLUSH_SEC,
    complete_with_heartbeat,
)
from ple_arena.harnesses.grok_hybrid.mcp_client import McpClient, load_catalogue
from ple_arena.harnesses.grok_hybrid.plan import normalize_path, parse_plan
from ple_arena.harnesses.grok_hybrid.ple_diag.deliverable import check_deliverable_bytes, draft_bytes
from ple_arena.harnesses.grok_hybrid.runtime import PROTOCOL_READ_LIMIT, task_shell
from ple_arena.interface import ExecResult, HttpResult, McpServer, ModelReply, Outcome, TaskMessage, ToolCall
from ple_arena.suite.grading import load_grader
from ple_arena.suite.models import chat_payload, load_scripted, parse_chat_body
from ple_arena.suite.tasks import discover_tasks
from ple_arena.testing import FakeClock, LocalBridge

_GOOD = '{"v": 1, "note": "baseline"}\n'
_BETTER = '{"v": 2, "note": "optimised"}\n'


class _Model:
    def __init__(self, replies: list[ModelReply]) -> None:
        self._replies = replies
        self.calls = 0
        self.tools: list[list[dict[str, Any]] | None] = []

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> ModelReply:
        del messages, options
        self.tools.append(tools)
        reply = self._replies[self.calls]
        self.calls += 1
        return reply


def _write(path: str, content: str, call_id: str) -> ModelReply:
    return ModelReply(
        content=None,
        tool_calls=(ToolCall(id=call_id, name="write_file", arguments=json.dumps({"path": path, "content": content})),),
        input_tokens=1,
        output_tokens=1,
        model="scripted",
    )


def _finish() -> ModelReply:
    return ModelReply(
        content=None,
        tool_calls=(ToolCall(id="f", name="finish", arguments=json.dumps({"summary": "done"})),),
        input_tokens=1,
        output_tokens=1,
        model="scripted",
    )


def test_p0_1_exec_deliverable_is_not_replaced_by_the_older_baseline(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Write /app/design.json.")
    command = 'printf \'%s\\n\' \'{"v": 2, "note": "optimised"}\' > design.json'
    model = _Model(
        [
            _write("design.json", _GOOD, "a"),
            ModelReply(
                content=None,
                tool_calls=(ToolCall(id="e", name="exec", arguments=json.dumps({"command": command})),),
                input_tokens=1,
                output_tokens=1,
                model="scripted",
            ),
            _write("design.json", "Draft pending diagnostic review.\n", "c"),
            _finish(),
        ]
    )
    asyncio.run(HARNESS.run(task, LocalBridge(tmp_path, task), model, FakeClock()))
    assert (tmp_path / "design.json").read_text() == _BETTER


def test_p0_3_sse_catalogue_loads(tmp_path: Path) -> None:
    task = TaskMessage(
        instruction="Write /app/valve.json.",
        mcp_servers=(McpServer(name="apps", url="http://127.0.0.1:9/mcp/"),),
    )
    bridge = _SseBridge(tmp_path, task)
    model = _Model([ModelReply(content='{"tag": "V-14", "count": 6}\n', input_tokens=1, output_tokens=1)])
    asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))
    names = _names(model.tools[0])
    assert "mcp_apps__valve_export" in names
    assert (tmp_path / "valve.json").read_text().startswith("{")


def test_p0_4_mcp_task_dispatches_the_tool_call(tmp_path: Path) -> None:
    task = TaskMessage(
        instruction="Write: /app/out.json\nUse the valve schedule.",
        mcp_servers=(McpServer(name="apps", url="http://127.0.0.1:9/mcp/"),),
    )
    bridge = _JsonBridge(tmp_path, task, "tag V-14 count 6")
    call = ModelReply(
        content=None,
        tool_calls=(ToolCall(id="c", name="mcp_apps__valve_export", arguments="{}"),),
        input_tokens=1,
        output_tokens=1,
        model="scripted",
    )
    model = _Model([call, ModelReply(content='{"tag": "V-14"}\n', input_tokens=1, output_tokens=1)])
    asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))
    assert bridge.calls == 1


def test_p0_5_cancel_does_not_write_or_block_on_a_thread(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Write memo.md.")
    clock = FakeClock(budget_sec=30)
    started = threading.Event()
    release = threading.Event()

    class Blocking:
        async def complete(
            self,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
            **options: Any,
        ) -> ModelReply:
            del messages, tools, options

            def block() -> None:
                started.set()
                release.wait(5)

            await asyncio.to_thread(block)
            return _write("memo.md", "late\n", "w")

    async def drive() -> tuple[ModelReply | None, float]:
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        call = asyncio.create_task(complete_with_heartbeat(Blocking(), [], None, clock, LocalBridge(tmp_path, task)))
        await asyncio.wait_for(asyncio.to_thread(started.wait), timeout=2)
        clock.advance(30)
        reply = await call
        return reply, loop.time() - started_at

    reply, waited = asyncio.run(drive())
    release.set()
    assert reply is None
    assert waited < 5
    assert waited < CANCEL_FLUSH_SEC + ABANDON_SEC + 1
    assert not (tmp_path / "memo.md").exists()

    holder = asyncio.Event()

    class Waiting:
        async def complete(
            self,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
            **options: Any,
        ) -> ModelReply:
            del messages, tools, options
            await holder.wait()
            return _write("after_cancel.txt", "no\n", "w")

    async def cancelled() -> Outcome:
        run = asyncio.create_task(HARNESS.run(task, LocalBridge(tmp_path, task), Waiting(), FakeClock()))
        await asyncio.sleep(0)
        run.cancel()
        return await run

    outcome = asyncio.run(cancelled())
    assert isinstance(outcome, Outcome)
    assert not (tmp_path / "after_cancel.txt").exists()


def test_p1_1_mcp_names_do_not_duplicate_builtins() -> None:
    entry = CatalogueTool("read_file", "Read a remote file.", {"type": "object", "properties": {}}, "apps", "http://h")
    pruned = prune_catalogue([entry], "read file")
    names = _names(list(pruned.tools))
    assert names.count("read_file") == 0
    assert "mcp_apps__read_file" in names


def test_p1_2_camel_case_is_found_pinned_and_not_a_substring() -> None:
    valve = CatalogueTool(
        "getValveSchedule",
        "Export the valve schedule.",
        {"type": "object", "properties": {"tag": {"type": "string", "description": "valve tag"}}},
        "apps",
        "http://h",
    )
    short = CatalogueTool("run", "Start a pump.", {"type": "object", "properties": {}}, "apps", "http://h")
    hits = search_hits([valve], "valve schedule")
    assert "getValveSchedule" in hits
    assert "tag:string" in hits
    pinned = prune_catalogue([valve, short], "read the file", pinned=("getValveSchedule",))
    assert "mcp_apps__getValveSchedule" in _names(list(pinned.tools))
    running = prune_catalogue([short], "running")
    assert "mcp_apps__run" not in _names(list(running.tools))
    page = search_hits([valve], "weather", offset=0)
    assert "Listing tools." in page


def test_p1_3_short_io_does_not_burn_the_budget_and_payload_omits_heartbeat_sec(tmp_path: Path) -> None:
    class Short:
        async def complete(
            self,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
            **options: Any,
        ) -> ModelReply:
            del messages, tools, options
            await asyncio.sleep(0.005)
            return ModelReply(content="ok", input_tokens=1, output_tokens=1)

    task = TaskMessage(instruction="Write memo.md.")
    clock = FakeClock()
    reply = asyncio.run(complete_with_heartbeat(Short(), [], None, clock, LocalBridge(tmp_path, task)))
    assert reply is not None
    assert reply.content == "ok"
    assert clock.elapsed() < 1800
    payload = chat_payload("scripted", [], None, {"stream": True, "heartbeat_sec": 600})
    assert payload["stream"] is True
    assert payload["stream_options"] == {"include_usage": True}
    assert "heartbeat_sec" not in payload
    commented = b': ping\n\nevent: message\ndata: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n'
    assert parse_chat_body(commented, "scripted").content == "hi"
    continued = (
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1",'
        b'"function":{"name":"exec","arguments":""}}]}}]}\n\n'
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"",'
        b'"function":{"arguments":"{}"}}]}}]}\n\n'
        b"data: [DONE]\n"
    )
    assert parse_chat_body(continued, "scripted").tool_calls[0].id == "call_1"


def test_p1_4_pdf_and_a_later_worksheet_pass() -> None:
    assert check_deliverable_bytes(".pdf", b"%PDF-1.4\n").ok
    assert check_deliverable_bytes(".ifc", b"ISO-10303-21;\n").ok
    assert check_deliverable_bytes(".yaml", b"width_m: 0.6\n").ok
    book = _workbook()
    report = check_deliverable_bytes(".xlsx", book)
    assert report.ok, report.to_json()


def test_p1_5_cross_check_draft_does_not_seal() -> None:
    checkpoint = BaselineCheckpoint(("note.md",), 5400)
    draft = b"# Calculation\n\nCross-check draft. No figure yet.\n"
    checkpoint.commit("note.md", draft)
    assert not checkpoint.sealed()
    checkpoint.commit("note.md", b"# Calculation\n\nThe figure is 12 kN.\n")
    assert checkpoint.sealed()


def test_p1_6_model_exec_prefixes_the_toolbelt_path(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Write memo.md.")
    bridge = _CommandBridge(tmp_path, task)
    command = "python3 -c 'import shapely'"
    model = _Model(
        [
            ModelReply(
                content=None,
                tool_calls=(ToolCall(id="e", name="exec", arguments=json.dumps({"command": command})),),
                input_tokens=1,
                output_tokens=1,
                model="scripted",
            ),
            _write("memo.md", "Toolbelt check memo.\n", "w"),
            _finish(),
        ]
    )
    asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))
    assert any(command.startswith('export PYTHONPATH="$PWD/.wheels/site') for command in bridge.commands)
    assert not any(path.startswith("/tmp/.toolbelt/") for path in bridge.paths)


def test_p1_7_session_is_reused_and_http_errors_fail(tmp_path: Path) -> None:
    task = TaskMessage(
        instruction="Write /app/valve.json.",
        mcp_servers=(McpServer(name="apps", url="http://127.0.0.1:9/mcp/"),),
    )
    bridge = _JsonBridge(tmp_path, task, "tag V-14")
    call = ModelReply(
        content=None,
        tool_calls=(
            ToolCall(id="c1", name="mcp_apps__valve_export", arguments="{}"),
            ToolCall(id="c2", name="mcp_apps__valve_export", arguments="{}"),
        ),
        input_tokens=1,
        output_tokens=1,
        model="scripted",
    )
    model = _Model([call, ModelReply(content='{"tag": "V-14"}\n', input_tokens=1, output_tokens=1)])
    asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))
    assert bridge.initializes == 1

    broken = _StatusBridge(tmp_path, task)
    empty = _Model([ModelReply(content='{"tag": "V-14"}\n', input_tokens=1, output_tokens=1)])
    asyncio.run(HARNESS.run(task, broken, empty, FakeClock()))
    assert "mcp_apps__valve_export" not in _names(empty.tools[0])


def test_p1_8_normalize_path_uses_the_workdir_and_rejects_dotdot() -> None:
    assert normalize_path("/work/out.json", "/work") == "out.json"
    assert normalize_path("/app/out.json", "/work") == ""
    assert normalize_path("../secret", "/work") == ""
    assert normalize_path("/work/../secret", "/work") == ""
    assert parse_plan("Write: /work/memo.md\n", "/work").outputs == ("memo.md",)
    assert parse_plan("Write: /app/memo.md\n", "/work").outputs == ()


def test_p1_9_scripted_turns_and_drafts_score_zero(tmp_path: Path) -> None:
    fixture = tmp_path / "turns.json"
    fixture.write_text(
        json.dumps(
            {
                "turns": [
                    {
                        "tool_calls": [{"id": "w", "name": "write_file", "arguments": "{}"}],
                        "input_tokens": 2,
                        "output_tokens": 1,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    model = load_scripted(fixture)
    reply = asyncio.run(model.complete([]))
    assert reply.tool_calls[0].name == "write_file"
    for spec in discover_tasks():
        dest = tmp_path / spec.id
        dest.mkdir()
        for name in spec.deliverables:
            path = dest / name
            data = draft_bytes(path.suffix)
            path.write_bytes(data if data is not None else b'{"status":"draft"}\n')
        graded = load_grader(spec.root)(dest)
        assert graded.score == 0.0, spec.id
        assert graded.hard_constraints_met is False


def test_p1_10_grader_traps(tmp_path: Path) -> None:
    ifc = load_grader(Path("suite/tasks/ifc-column-schema"))
    (tmp_path / "column.json").write_text(
        json.dumps({"entity": "IFCCOLUMN", "height_mm": 3600, "width_mm": -1, "depth_mm": -135000}),
        encoding="utf-8",
    )
    assert ifc(tmp_path).score < 1
    (tmp_path / "column.json").write_text(
        json.dumps({"entity": "IFCCOLUMN", "height_mm": 3600, "width_mm": 300, "depth_mm": 450}),
        encoding="utf-8",
    )
    assert ifc(tmp_path).score == 1

    bolts = load_grader(Path("suite/tasks/bolt-pitch-check"))
    (tmp_path / "bolts.json").write_text(
        json.dumps({"diameter_mm": 20, "pitch_mm": 75, "meets_3d": True}),
        encoding="utf-8",
    )
    assert bolts(tmp_path).score == 1
    (tmp_path / "bolts.json").write_text(
        json.dumps({"diameter_mm": 20, "pitch_mm": 50, "meets_3d": False}),
        encoding="utf-8",
    )
    assert bolts(tmp_path).score == 1

    duty = load_grader(Path("suite/tasks/pump-duty-band"))
    (tmp_path / "duty.json").write_text(json.dumps({"head_m": 18, "power_kw": 999999}), encoding="utf-8")
    graded = duty(tmp_path)
    assert graded.hard_constraints_met is False
    assert graded.score < 0.8

    trench = load_grader(Path("suite/tasks/trench-cost-bound"))
    (tmp_path / "trench.json").write_text(
        json.dumps({"width_m": 0.6, "depth_m": 1.2, "cost": 999999}),
        encoding="utf-8",
    )
    graded = trench(tmp_path)
    assert graded.hard_constraints_met is False

    assert not Path("suite/tasks/mcp-boring-log/workspace/depths.csv").exists()


def test_new_p0_1_task_shell_covers_compound_commands(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Write memo.md.", workdir="/app")
    bridge = LocalBridge(tmp_path, task)
    commands = (
        'echo hi && python3 -c \'import os; print(os.environ.get("PYTHONPATH", ""))\'',
        "if true; then python3 -c 'import os; print(os.environ[\"PYTHONPATH\"])'; fi",
    )
    for command in commands:
        result = asyncio.run(bridge.exec(task_shell(command), timeout_sec=30))
        assert result.exit_code == 0, result.output
        assert ".wheels/site" in result.output


def test_new_p0_2_deliverable_line_does_not_overwrite_a_pdf(tmp_path: Path) -> None:
    (tmp_path / "report.pdf").write_bytes(b"%PDF-1.4\n")
    task = TaskMessage(instruction="Deliverable: /app/report.pdf\nSummarise the drawing.\n", workdir="/app")
    reply = ModelReply(
        content="# Calculation\n\nCross-check draft. No figure yet.\n",
        input_tokens=1,
        output_tokens=1,
        model="scripted",
    )
    model = _Model([reply] * 24)
    outcome = asyncio.run(HARNESS.run(task, LocalBridge(tmp_path, task), model, FakeClock()))
    assert outcome.error is None
    assert (tmp_path / "report.pdf").read_bytes() == b"%PDF-1.4\n"
    assert model.tools[0] is not None
    assert any(tool.get("function", {}).get("name") == "exec" for tool in model.tools[0])
    paths = deliverable_paths("Deliverable: /app/../secret.md\n", "/app")
    assert paths == ["/app/deliverable.md"]


def test_new_p0_3_each_task_client_initializes_and_a_404_retries(tmp_path: Path) -> None:
    task = TaskMessage(
        instruction="Write /app/valve.json.",
        mcp_servers=(McpServer(name="apps", url="http://127.0.0.1:9/mcp/"),),
    )
    bridge = _JsonBridge(tmp_path, task, "tag V-14")
    first = asyncio.run(load_catalogue(bridge, task.mcp_servers, McpClient()))
    second = asyncio.run(load_catalogue(bridge, task.mcp_servers, McpClient()))
    assert first.tools
    assert second.tools
    assert bridge.initializes == 2

    stale = _StaleBridge(tmp_path, task)
    loaded = asyncio.run(load_catalogue(stale, task.mcp_servers, McpClient()))
    assert stale.initializes == 2
    assert loaded.tools


def test_new_p0_4_prose_does_not_finish_a_docx(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Write /app/memo.docx.", workdir="/app")
    reply = ModelReply(
        content="Let me first check feeder.txt before calculating.\n",
        input_tokens=1,
        output_tokens=1,
        model="scripted",
    )
    outcome = asyncio.run(HARNESS.run(task, LocalBridge(tmp_path, task), _Model([reply] * 24), FakeClock()))
    assert outcome.error is not None
    assert "Let me first check" not in _docx_text(tmp_path / "memo.docx")


def test_new_p0_5_mid_turn_cancel_skips_later_tools(tmp_path: Path) -> None:
    clock = FakeClock()
    task = TaskMessage(instruction="Write memo.md.", workdir="/app")
    bridge = _BurnBridge(tmp_path, task, clock)
    call = ModelReply(
        content=None,
        tool_calls=(
            ToolCall(id="e", name="exec", arguments=json.dumps({"command": "echo hi"})),
            ToolCall(id="w", name="write_file", arguments=json.dumps({"path": "after.txt", "content": "late"})),
        ),
        input_tokens=1,
        output_tokens=1,
        model="scripted",
    )
    outcome = asyncio.run(HARNESS.run(task, bridge, _Model([call]), clock))
    assert isinstance(outcome, Outcome)
    assert bridge.execs == 1
    assert not (tmp_path / "after.txt").exists()

    stopped = FakeClock(budget_sec=0)
    cross = TaskMessage(instruction="[cross-check]\nDeliverable: /app/calc.md\n", workdir="/app")
    asyncio.run(run_cross_check(cross, LocalBridge(tmp_path, cross), _Model([]), stopped))
    assert not (tmp_path / "calc.md").exists()


def test_header_csv_and_capped_zip_follow_the_seal_rules() -> None:
    header = b"name,status,symbolic,numerical,units,tolerance_rel,tolerance_abs,figure,explanation\n"
    drafts = BaselineCheckpoint(("out.csv",), 5400)
    drafts.commit("out.csv", header)
    assert not drafts.sealed()
    assert draft_bytes(".ifc") is None
    blob = b"PK\x03\x04" + b"\x00" * (PROTOCOL_READ_LIMIT - 4)
    capped = BaselineCheckpoint(("book.xlsx",), 5400)
    capped.commit("book.xlsx", blob)
    assert capped.sealed()


def test_public_names_stay_unique_and_browse_pages_are_not_pinned() -> None:
    dash = CatalogueTool("get-valve", "Valve.", {"type": "object", "properties": {}}, "apps", "http://h")
    under = CatalogueTool("get_valve", "Other valve.", {"type": "object", "properties": {}}, "apps", "http://h")
    cad = CatalogueTool("export", "Cad export.", {"type": "object", "properties": {}}, "cad", "http://cad")
    docs = CatalogueTool("export", "Doc export.", {"type": "object", "properties": {}}, "docs", "http://docs")
    query = "get-valve get_valve export"
    sent = _names(list(prune_catalogue([dash, under, cad, docs], query).tools))
    mcp = [name for name in sent if name.startswith("mcp_")]
    assert len(mcp) == len(set(mcp))
    assert all(len(name) <= 64 for name in mcp)
    assert "mcp_cad__export" in mcp
    assert "mcp_docs__export" in mcp
    sheet = CatalogueTool("sheets/read", "Read a sheet.", {"type": "object", "properties": {}}, "apps", "http://h")
    hits = search_hits([sheet], "sheets")
    pinned: set[str] = set()
    _pin_search(hits, pinned)
    assert pinned == {"mcp_apps__sheets_read"}
    _pin_search(search_hits([sheet, dash], "weather"), pinned)
    assert pinned == {"mcp_apps__sheets_read"}


def test_cross_check_does_not_overwrite_office_binaries(tmp_path: Path) -> None:
    instruction = "[cross-check]\nDeliverable: /app/book.xlsx\nDeliverable: /app/memo.docx\n"
    assert cross_check_applies(instruction) is False
    xlsx = b"PK\x03\x04xlsx-bytes"
    docx = b"PK\x03\x04docx-bytes"
    (tmp_path / "book.xlsx").write_bytes(xlsx)
    (tmp_path / "memo.docx").write_bytes(docx)
    task = TaskMessage(instruction=instruction, workdir="/app")
    reply = ModelReply(content="# Calculation\n\nCross-check draft.\n", input_tokens=1, output_tokens=1)
    asyncio.run(HARNESS.run(task, LocalBridge(tmp_path, task), _Model([reply] * 24), FakeClock()))
    assert (tmp_path / "book.xlsx").read_bytes() == xlsx
    assert (tmp_path / "memo.docx").read_bytes() == docx


def test_zero_budget_writes_nothing_and_a_failed_draft_is_an_outcome(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Write: /app/note.md\n", workdir="/app")
    stopped = asyncio.run(HARNESS.run(task, LocalBridge(tmp_path, task), _Model([]), FakeClock(budget_sec=0)))
    assert isinstance(stopped, Outcome)
    assert not any(tmp_path.rglob("*"))

    class _RejectWrite(LocalBridge):
        async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
            del path, content, append
            return False

    tight = TaskMessage(instruction="Write: /app/note.md\n", workdir="/app")
    failed = asyncio.run(HARNESS.run(tight, _RejectWrite(tmp_path, tight), _Model([]), FakeClock()))
    assert failed.error is not None
    assert not (tmp_path / ".diagnostics").exists()


def test_truncated_ifc_does_not_crash_the_baseline_commit() -> None:
    raw = b"ISO-10303-21;\n" + (b"A" * PROTOCOL_READ_LIMIT) + b"\xc3"
    checkpoint = BaselineCheckpoint(("column.ifc",), 5400)
    checkpoint.commit("column.ifc", raw)
    assert checkpoint.sealed()


def _docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        return archive.read("word/document.xml").decode()


def _names(tools: list[dict[str, Any]] | None) -> list[str]:
    found: list[str] = []
    for tool in tools or []:
        function = tool.get("function")
        if isinstance(function, dict) and isinstance(function.get("name"), str):
            found.append(function["name"])
    return found


def _workbook() -> bytes:
    sheet1 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData/></worksheet>'
    )
    sheet2 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row r="1"><c r="A1"><v>1</v></c></row></sheetData></worksheet>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        "</Types>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/>'
        '<sheet name="Sheet2" sheetId="2" r:id="rId2"/></sheets></workbook>'
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/worksheets/sheet1.xml", sheet1)
        archive.writestr("xl/worksheets/sheet2.xml", sheet2)
    return buffer.getvalue()


class _SseBridge(LocalBridge):
    async def http(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout_sec: int | None = None,
    ) -> HttpResult:
        del method, url, headers, timeout_sec
        payload = json.loads(body or b"{}")
        method_name = payload.get("method")
        request_id = payload.get("id")
        if method_name == "notifications/initialized":
            return HttpResult(ok=True, status=202, body=b"")
        if method_name == "initialize":
            result = {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "serverInfo": {"name": "apps", "version": "0"},
            }
        elif method_name == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "valve_export",
                        "description": "Export the valve schedule.",
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                ]
            }
        else:
            result = {"content": [{"type": "text", "text": "tag V-14"}]}
        data = json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result})
        return HttpResult(
            ok=True,
            status=200,
            headers={"Content-Type": "text/event-stream"},
            body=f"data: {data}\n\n".encode(),
        )


class _JsonBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage, text: str) -> None:
        super().__init__(workdir, task)
        self.text = text
        self.initializes = 0
        self.calls = 0

    async def http(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout_sec: int | None = None,
    ) -> HttpResult:
        del method, url, headers, timeout_sec
        payload = json.loads(body or b"{}")
        method_name = payload.get("method")
        if method_name == "initialize":
            self.initializes += 1
            result = {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "serverInfo": {"name": "apps", "version": "0"},
            }
            headers_out = {"Mcp-Session-Id": "once"}
        elif method_name == "notifications/initialized":
            return HttpResult(ok=True, status=202, body=b"")
        elif method_name == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "valve_export",
                        "description": "Export the valve schedule.",
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                ]
            }
            headers_out = {}
        else:
            self.calls += 1
            result = {"content": [{"type": "text", "text": self.text}], "isError": False}
            headers_out = {}
        body_out = json.dumps({"jsonrpc": "2.0", "id": payload.get("id"), "result": result}).encode()
        return HttpResult(ok=True, status=200, headers=headers_out, body=body_out)


class _StatusBridge(LocalBridge):
    async def http(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout_sec: int | None = None,
    ) -> HttpResult:
        del method, url, headers, body, timeout_sec
        return HttpResult(ok=False, status=500, error="HTTP 500")


class _CommandBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage) -> None:
        super().__init__(workdir, task)
        self.commands: list[str] = []
        self.paths: list[str] = []

    async def exec(self, command: str, timeout_sec: int | None = None):  # type: ignore[no-untyped-def]
        self.commands.append(command)
        return await super().exec(command, timeout_sec)

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        self.paths.append(path)
        return await super().write_file(path, content, append=append)


class _StaleBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage) -> None:
        super().__init__(workdir, task)
        self.initializes = 0

    async def http(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout_sec: int | None = None,
    ) -> HttpResult:
        del method, url, timeout_sec
        payload = json.loads(body or b"{}")
        method_name = payload.get("method")
        if method_name == "initialize":
            self.initializes += 1
            session = "stale" if self.initializes == 1 else "fresh"
            result = {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "serverInfo": {"name": "apps", "version": "0"},
            }
            encoded = json.dumps({"jsonrpc": "2.0", "id": payload.get("id"), "result": result}).encode()
            return HttpResult(ok=True, status=200, headers={"Mcp-Session-Id": session}, body=encoded)
        if method_name == "notifications/initialized":
            return HttpResult(ok=True, status=202, body=b"")
        if (headers or {}).get("Mcp-Session-Id") == "stale":
            return HttpResult(ok=False, status=404, error="HTTP 404")
        result = {
            "tools": [
                {
                    "name": "valve_export",
                    "description": "Export the valve schedule.",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ]
        }
        encoded = json.dumps({"jsonrpc": "2.0", "id": payload.get("id"), "result": result}).encode()
        return HttpResult(ok=True, status=200, body=encoded)


class _BurnBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage, clock: FakeClock) -> None:
        super().__init__(workdir, task)
        self.clock = clock
        self.execs = 0

    async def exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        del command, timeout_sec
        self.execs += 1
        left = self.clock.remaining()
        if left:
            self.clock.advance(left)
        return ExecResult(exit_code=0, output="ok")
