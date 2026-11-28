import asyncio
import json
import struct
import zipfile
import zlib
from collections.abc import Callable, Sequence
from io import BytesIO
from pathlib import Path
from typing import Any

from ple_arena.harnesses.ledger_adaptive import HARNESS
from ple_arena.harnesses.ledger_adaptive.drafts import discover_deliverables
from ple_arena.harnesses.ledger_adaptive.gate import file_ok, verify_deliverables
from ple_arena.harnesses.ledger_adaptive.policy import marginal_stop
from ple_arena.harnesses.ledger_adaptive.scripted_run import scripted_payload
from ple_arena.harnesses.ledger_adaptive.staging import stage_artifacts
from ple_arena.interface import (
    ExecResult,
    Harness,
    HttpResult,
    McpServer,
    ModelReply,
    Outcome,
    TaskMessage,
    ToolCall,
)
from ple_arena.testing import FakeClock, LocalBridge

_CHECKS = "UNIT 10 m + 2 m\nSYMPY (x-1)*(x+1) == x**2 - 1\n"
_NOTE = "/app/out/note.md"


def _note(marker: str) -> str:
    return f"{marker}\n{_CHECKS}"


def _write(
    path: str,
    content: str,
    objective: float,
    call_id: str,
    tokens: tuple[int, int] = (1, 1),
    *,
    score_in_file: bool = True,
) -> ModelReply:
    body = content
    if score_in_file and not content.startswith("OBJECTIVE ") and "\nOBJECTIVE " not in content:
        body = f"{content}OBJECTIVE {objective}\n"
    call = ToolCall(call_id, "write_file", json.dumps({"path": path, "content": body}))
    return ModelReply(
        content=f"note {objective}\n",
        tool_calls=(call,),
        input_tokens=tokens[0],
        output_tokens=tokens[1],
    )


def _cost(outcome: Outcome) -> dict[str, int]:
    block = outcome.final_message.split("ledger_adaptive_cost\n", 1)[1]
    parsed: dict[str, int] = {}
    for line in block.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        parsed[key] = int(value)
    return parsed


class RecordingBridge:
    def __init__(self, inner: LocalBridge) -> None:
        self.inner = inner
        self.writes: list[tuple[str, bytes]] = []
        self.execs: list[str] = []

    async def exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        self.execs.append(command)
        return await self.inner.exec(command, timeout_sec)

    async def read_file(self, path: str) -> bytes | None:
        return await self.inner.read_file(path)

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        self.writes.append((path, content))
        return await self.inner.write_file(path, content, append=append)

    async def http(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout_sec: int | None = None,
    ) -> HttpResult:
        return await self.inner.http(method, url, headers, body, timeout_sec)

    async def log(self, text: str) -> None:
        await self.inner.log(text)

    async def usage(self, model: str | None, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0) -> None:
        await self.inner.usage(model, input_tokens, output_tokens, cache_read_tokens)


class RecordingModel:
    def __init__(self, replies: Sequence[ModelReply] = (), *, fn: Callable[[int], ModelReply] | None = None) -> None:
        self._replies = replies
        self._fn = fn
        self.calls: list[list[dict[str, Any]]] = []
        self.tools: list[list[dict[str, Any]] | None] = []

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> ModelReply:
        del options
        self.calls.append(messages)
        self.tools.append(tools)
        index = len(self.calls) - 1
        if self._fn is not None:
            return self._fn(index)
        if index >= len(self._replies):
            msg = "RecordingModel ran out of replies"
            raise RuntimeError(msg)
        return self._replies[index]


def _drive(
    tmp: Path,
    instruction: str,
    model: RecordingModel,
    *,
    budget: float = 21600,
    task: TaskMessage | None = None,
    bridge: RecordingBridge | None = None,
) -> tuple[Outcome, RecordingBridge, RecordingModel]:
    message = task if task is not None else TaskMessage(instruction=instruction)
    wrapped = bridge if bridge is not None else RecordingBridge(LocalBridge(tmp, message))
    outcome = asyncio.run(HARNESS.run(message, wrapped, model, FakeClock(budget)))
    return outcome, wrapped, model


def _assert_cost(outcome: Outcome, bridge: RecordingBridge) -> dict[str, int]:
    parsed = _cost(outcome)
    assert set(parsed) == {"turns_used", "tool_bytes_forwarded", "input_tokens", "output_tokens"}
    assert sum(row[1] for row in bridge.inner.usage_records) == parsed["input_tokens"]
    assert sum(row[2] for row in bridge.inner.usage_records) == parsed["output_tokens"]
    logged = [json.loads(line)["ledger_adaptive_cost"] for line in bridge.inner.logs]
    assert logged[-1] == parsed
    return parsed


def _tool_names(tools: list[dict[str, Any]] | None) -> list[str]:
    assert tools is not None
    return [item["function"]["name"] for item in tools]


def test_harness_importable() -> None:
    assert HARNESS.name == "ledger_adaptive"
    assert isinstance(HARNESS, Harness)


def test_marginal_stop_threshold() -> None:
    assert marginal_stop([0.5, 0.0], 0.5) is False
    assert marginal_stop([0.5, 0.0, 0.0], 0.5) is True
    assert marginal_stop([0.2, 0.2], 0.4) is False
    assert marginal_stop([], None) is False
    assert marginal_stop([0.0, 0.2], 0.2) is False
    assert marginal_stop([-1.0, 0.05], -0.95) is False
    assert marginal_stop([0.0, 0.0], 0.0) is True


def test_verify_deliverables_accepts_a_checked_note() -> None:
    good = verify_deliverables({_NOTE: _note("ok").encode()})
    assert good.passed
    bad_units = verify_deliverables({_NOTE: b"UNIT 10 m + 2 s\nSYMPY (x-1)*(x+1) == x**2 - 1\n"})
    assert not bad_units.passed
    assert bad_units.files_ok
    assert not bad_units.units_ok
    assert bad_units.sympy_ok
    bad_sympy = verify_deliverables({_NOTE: b"UNIT 10 m + 2 m\nSYMPY 1 == 2\n"})
    assert not bad_sympy.passed
    assert bad_sympy.units_ok
    assert not bad_sympy.sympy_ok


def test_plateau_stops_after_three_turns(tmp_path: Path) -> None:
    replies = [
        _write(_NOTE, _note("FIRST"), 0.5, "w0", (10, 5)),
        ModelReply(content="OBJECTIVE 0.5\n", input_tokens=8, output_tokens=4),
        ModelReply(content="OBJECTIVE 0.5\n", input_tokens=6, output_tokens=3),
    ]
    outcome, bridge, model = _drive(tmp_path, f"Write {_NOTE}", RecordingModel(replies))
    cost = _assert_cost(outcome, bridge)
    assert outcome.error is None
    assert cost["turns_used"] == 3
    assert cost["input_tokens"] == 24
    assert cost["output_tokens"] == 12
    assert len(model.calls) == 3
    assert "FIRST" in (tmp_path / "out" / "note.md").read_text()


def test_rising_objective_hits_the_hard_cap(tmp_path: Path) -> None:
    def reply(index: int) -> ModelReply:
        return _write(_NOTE, _note(f"step-{index}"), 0.2 * (index + 1), f"w{index}")

    outcome, bridge, model = _drive(tmp_path, f"Write {_NOTE}", RecordingModel(fn=reply))
    cost = _assert_cost(outcome, bridge)
    assert outcome.error is None
    assert cost["turns_used"] == 8
    assert len(model.calls) == 8
    text = (tmp_path / "out" / "note.md").read_text()
    assert text.startswith("step-7\n")


def test_gate_refusal_keeps_a_parseable_file(tmp_path: Path) -> None:
    def reply(index: int) -> ModelReply:
        return _write(_NOTE, "no checks\n", 0.9, f"w{index}", score_in_file=False)

    outcome, bridge, _model = _drive(tmp_path, f"Write {_NOTE}", RecordingModel(fn=reply))
    cost = _assert_cost(outcome, bridge)
    assert outcome.error == "verification gate did not pass"
    assert cost["turns_used"] == 8
    assert (tmp_path / "out" / "note.md").read_text() == "no checks\n"


def test_bad_units_do_not_seal(tmp_path: Path) -> None:
    body = "UNIT 10 m + 2 s\nSYMPY (x-1)*(x+1) == x**2 - 1\n"

    def reply(index: int) -> ModelReply:
        return _write(_NOTE, body, 0.9, f"w{index}")

    outcome, _bridge, model = _drive(tmp_path, f"Write {_NOTE}", RecordingModel(fn=reply))
    assert outcome.error == "verification gate did not pass"
    assert len(model.calls) == 8


def test_bad_sympy_does_not_seal(tmp_path: Path) -> None:
    body = "UNIT 10 m + 2 m\nSYMPY 1 == 2\n"

    def reply(index: int) -> ModelReply:
        return _write(_NOTE, body, 0.9, f"w{index}")

    outcome, _bridge, model = _drive(tmp_path, f"Write {_NOTE}", RecordingModel(fn=reply))
    assert outcome.error == "verification gate did not pass"
    assert len(model.calls) == 8


def test_bad_pdf_restores_a_parseable_draft(tmp_path: Path) -> None:
    path = "/app/out/report.pdf"

    def reply(index: int) -> ModelReply:
        return _write(path, "not a pdf", 0.9, f"w{index}", score_in_file=False)

    outcome, _bridge, _model = _drive(tmp_path, f"Write {path}", RecordingModel(fn=reply))
    data = (tmp_path / "out" / "report.pdf").read_bytes()
    assert outcome.error == "verification gate did not pass"
    assert data.startswith(b"%PDF-")
    assert b"%%EOF" in data


def test_monotonic_seal_keeps_only_a_higher_objective(tmp_path: Path) -> None:
    replies = [
        _write(_NOTE, _note("HIGH-A"), 0.4, "w0"),
        _write(_NOTE, _note("LOW"), 0.3, "w1"),
        _write(_NOTE, _note("HIGH-B"), 0.7, "w2"),
        ModelReply(content="OBJECTIVE 0.7\n", input_tokens=1, output_tokens=1),
        ModelReply(content="OBJECTIVE 0.7\n", input_tokens=1, output_tokens=1),
    ]
    outcome, bridge, _model = _drive(tmp_path, f"Write {_NOTE}", RecordingModel(replies))
    cost = _assert_cost(outcome, bridge)
    assert outcome.error is None
    assert cost["turns_used"] == 5
    final = (tmp_path / "out" / "note.md").read_text()
    assert final.startswith("HIGH-B\n")
    assert "LOW" not in final
    bodies = [payload.decode() for path, payload in bridge.writes if path == _NOTE]
    low_at = next(index for index, body in enumerate(bodies) if body.startswith("LOW\n"))
    high_a_after = next(index for index, body in enumerate(bodies) if index > low_at and body.startswith("HIGH-A\n"))
    high_b_after = next(
        index for index, body in enumerate(bodies) if index > high_a_after and body.startswith("HIGH-B\n")
    )
    assert high_b_after > high_a_after > low_at


def test_staging_second_run_does_not_rewrite_wheels(tmp_path: Path) -> None:
    instruction = f"Write {_NOTE}"
    message = TaskMessage(instruction=instruction)
    bridge = RecordingBridge(LocalBridge(tmp_path, message))

    def replies() -> RecordingModel:
        return RecordingModel(
            [
                _write(_NOTE, _note("FIRST"), 0.5, "w0"),
                ModelReply(content="OBJECTIVE 0.5\n", input_tokens=1, output_tokens=1),
                ModelReply(content="OBJECTIVE 0.5\n", input_tokens=1, output_tokens=1),
            ]
        )

    _drive(tmp_path, instruction, replies(), task=message, bridge=bridge)
    before = [path for path, _payload in bridge.writes if ".ledger_adaptive/wheels/" in path]
    assert before
    _drive(tmp_path, instruction, replies(), task=message, bridge=bridge)
    after = [path for path, _payload in bridge.writes if ".ledger_adaptive/wheels/" in path]
    assert after == before
    stamp = tmp_path / ".ledger_adaptive" / "wheels" / "base_marker.txt"
    assert stamp.read_bytes() == b"ledger_adaptive staging v1\n"


class _McpBridge(RecordingBridge):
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
        rpc = payload.get("method")
        if rpc == "initialize":
            return HttpResult(
                ok=True,
                status=200,
                headers={"Mcp-Session-Id": "s", "MCP-Protocol-Version": "2024-11-05"},
                body=json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2024-11-05"}}).encode(),
            )
        if rpc == "notifications/initialized":
            return HttpResult(ok=True, status=202, body=b"")
        if rpc == "tools/list":
            tools = [
                {"name": "alpha", "description": "a", "inputSchema": {"type": "object"}},
                {"name": "beta", "description": "b", "inputSchema": {"type": "object"}},
                {"name": "gamma", "description": "c", "inputSchema": {"type": "object"}},
            ]
            listed = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": tools}}).encode()
            return HttpResult(ok=True, status=200, body=listed)
        return HttpResult(ok=True, status=200, body=b'{"jsonrpc":"2.0","id":3,"result":{}}')


def test_history_kept_and_unused_tools_drop_later(tmp_path: Path) -> None:
    message = TaskMessage(instruction=f"Write {_NOTE}", mcp_servers=(McpServer("apps", "http://127.0.0.1:9/mcp/"),))
    bridge = _McpBridge(LocalBridge(tmp_path, message))

    def reply(index: int) -> ModelReply:
        calls: list[ToolCall] = []
        if index == 0:
            calls.append(ToolCall("a", "alpha", "{}"))
        body = _note(f"step-{index}") + f"OBJECTIVE {0.2 * (index + 1)}\n"
        calls.append(ToolCall(f"w{index}", "write_file", json.dumps({"path": _NOTE, "content": body})))
        return ModelReply(
            content=f"step-{index}-kept\n",
            tool_calls=tuple(calls),
            input_tokens=1,
            output_tokens=1,
        )

    outcome, _bridge, model = _drive(
        tmp_path, message.instruction, RecordingModel(fn=reply), task=message, bridge=bridge
    )
    cost = _assert_cost(outcome, bridge)
    assert cost["turns_used"] == 8
    assert "step-0-kept" in json.dumps(model.calls[3])
    assert "beta" in _tool_names(model.tools[0])
    assert "beta" in _tool_names(model.tools[2])
    assert "beta" in _tool_names(model.tools[3])
    assert "beta" not in _tool_names(model.tools[4])
    for offered in model.tools:
        names = _tool_names(offered)
        for core in ("batch", "exec", "read_file", "write_file"):
            assert core in names
    forwarded = 0
    for offered in model.tools:
        assert offered is not None
        forwarded += len(json.dumps(offered, separators=(",", ":"), sort_keys=True).encode())
    assert cost["tool_bytes_forwarded"] == forwarded


def test_batch_runs_each_call(tmp_path: Path) -> None:
    batch = {
        "calls": [
            {"name": "exec", "arguments": {"command": "echo one"}},
            {"name": "exec", "arguments": {"command": "echo two"}},
            {"name": "write_file", "arguments": {"path": _NOTE, "content": _note("BATCH") + "OBJECTIVE 0.5\n"}},
        ]
    }
    replies = [
        ModelReply(
            content="OBJECTIVE 0.5\n",
            tool_calls=(ToolCall("b", "batch", json.dumps(batch)),),
            input_tokens=1,
            output_tokens=1,
        ),
        ModelReply(content="OBJECTIVE 0.5\n", input_tokens=1, output_tokens=1),
        ModelReply(content="OBJECTIVE 0.5\n", input_tokens=1, output_tokens=1),
    ]
    outcome, bridge, _model = _drive(tmp_path, f"Write {_NOTE}", RecordingModel(replies))
    assert outcome.error is None
    assert [command for command in bridge.execs if command.startswith("echo ")] == ["echo one", "echo two"]
    assert (tmp_path / "out" / "note.md").read_text().startswith("BATCH\n")


def test_clock_margin_skips_the_model(tmp_path: Path) -> None:
    outcome, bridge, model = _drive(tmp_path, "Finish the task.", RecordingModel([]), budget=0.5)
    cost = _assert_cost(outcome, bridge)
    assert model.calls == []
    assert cost["turns_used"] == 0
    assert outcome.error == "verification gate did not pass"
    assert (tmp_path / "out" / "answer.md").read_text() == "Draft.\n"


def test_scripted_payload_records_the_plateau(tmp_path: Path) -> None:
    payload = scripted_payload("abc", tmp_path)
    row = payload["tasks"][0]
    assert payload["harness"] == "ledger_adaptive"
    assert payload["model"] == "scripted"
    assert payload["mean_score"] == 0.5
    assert row["score"] == 0.5
    assert row["turns_used"] == 3
    assert row["input_tokens"] == 24
    assert row["output_tokens"] == 12
    assert row["error"] is None
    assert row["hard_constraints_met"] is True


def test_chat_objective_does_not_replace_the_file_score(tmp_path: Path) -> None:
    good = _note("GOOD") + "OBJECTIVE 0.4\n"
    replies = [
        _write(_NOTE, good, 0.4, "w0", score_in_file=False),
        ModelReply(content="OBJECTIVE 0.99\n", input_tokens=1, output_tokens=1),
        _write(_NOTE, "stub\n", 9.0, "w1", score_in_file=False),
        ModelReply(content="OBJECTIVE 9\n", input_tokens=1, output_tokens=1),
    ]
    outcome, _bridge, _model = _drive(tmp_path, f"Write {_NOTE}", RecordingModel(replies))
    final = (tmp_path / "out" / "note.md").read_text()
    assert outcome.error is None
    assert final.startswith("GOOD\n")
    assert "stub" not in final
    assert "Sealed objective 0.4." in outcome.final_message


def test_failed_rollback_sets_error(tmp_path: Path) -> None:
    for explode in (False, True):
        message = TaskMessage(instruction=f"Write {_NOTE}")
        bridge = _RestoreFails(LocalBridge(tmp_path, message), explode=explode)
        replies = [
            _write(_NOTE, _note("GOOD"), 0.4, "w0"),
            _write(_NOTE, "stub\n", 0.1, "w1", score_in_file=False),
            ModelReply(content="OBJECTIVE 0.4\n", input_tokens=1, output_tokens=1),
        ]
        outcome = asyncio.run(HARNESS.run(message, bridge, RecordingModel(replies), FakeClock(21600)))
        assert outcome.error == "rollback failed"
        assert (tmp_path / "out" / "note.md").read_text() == "stub\n"


def test_corrupt_packages_score_zero() -> None:
    empty_ifc = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"
    assert file_ok("/app/out/a.pdf", b"%PDF-1.4\n%%EOF") is False
    assert file_ok("/app/out/a.ifc", empty_ifc) is False
    assert file_ok("/app/out/a.docx", _zip_bytes("word/document.xml", b"not xml")) is False
    assert file_ok("/app/out/a.xlsx", _corrupt_crc()) is False
    result = verify_deliverables({"/app/out/a.docx": _broken_deflate(), _NOTE: _note("x").encode()})
    assert result.passed is False
    assert result.files_ok is False


def test_power_token_and_real_packages() -> None:
    power = verify_deliverables({_NOTE: b"UNIT 10 m + 2 m\nSYMPY x^2 == x**2\n"})
    assert power.passed
    broken = verify_deliverables({_NOTE: b"UNIT 10 m + 2 m\nSYMPY ( == )\n"})
    assert not broken.passed
    assert broken.units_ok
    assert not broken.sympy_ok
    packed = _ooxml_with_checks()
    assert verify_deliverables({"/app/out/report.docx": packed}).passed
    assert verify_deliverables({"/app/out/report.pdf": _flate_pdf()}).passed
    body = json.dumps({"unit": "10 m + 2 m", "sympy": "(x-1)*(x+1) == x**2 - 1", "objective": 0.4}).encode()
    assert verify_deliverables({"/app/out/answer.json": body}).passed


def test_done_without_a_numeric_objective(tmp_path: Path) -> None:
    replies = [
        _write(_NOTE, _note("DONE"), 0.0, "w0", score_in_file=False),
        ModelReply(content="no number\n", input_tokens=1, output_tokens=1),
        ModelReply(content="OBJECTIVE 9\n", input_tokens=1, output_tokens=1),
    ]
    outcome, _bridge, _model = _drive(tmp_path, f"Write {_NOTE}", RecordingModel(replies))
    assert outcome.error is None
    assert "Sealed objective 0.0." in outcome.final_message
    assert (tmp_path / "out" / "note.md").read_text().startswith("DONE\n")


def test_discovery_skips_inputs_dotdot_and_keeps_case() -> None:
    instruction = "Read /app/input.csv and /app/../secret.md. Write /app/out/Report.PDF."
    assert discover_deliverables(instruction, "/app") == ["/app/out/Report.PDF"]


def test_staging_refuses_symlink_and_escape(tmp_path: Path) -> None:
    wheels = tmp_path / ".ledger_adaptive" / "wheels"
    wheels.mkdir(parents=True)
    sentinel = tmp_path / "sentinel.txt"
    sentinel.write_bytes(b"keep\n")
    (wheels / "base_marker.txt").symlink_to(sentinel)
    message = TaskMessage(instruction=f"Write {_NOTE}")
    bridge = RecordingBridge(LocalBridge(tmp_path, message))
    replies = [
        _write(_NOTE, _note("FIRST"), 0.5, "w0"),
        ModelReply(content="note\n", input_tokens=1, output_tokens=1),
        ModelReply(content="note\n", input_tokens=1, output_tokens=1),
    ]
    outcome, _bridge, _model = _drive(
        tmp_path, message.instruction, RecordingModel(replies), task=message, bridge=bridge
    )
    assert outcome.error is None
    assert sentinel.read_bytes() == b"keep\n"
    escaped = TaskMessage(instruction="Write /app/out/note.md", workdir="/app/../outside")
    sink = RecordingBridge(LocalBridge(tmp_path, escaped))
    asyncio.run(stage_artifacts(sink, escaped.workdir, ["/app/out/note.md"]))
    assert [path for path, _payload in sink.writes if ".ledger_adaptive" in path] == []


def test_surrogate_nul_and_non_utf8_do_not_crash(tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "note.md").write_bytes(b"\xff\xfe bad")
    good = "\ud800\n" + _note("SAFE") + "OBJECTIVE 0.2\n"
    replies = [
        ModelReply(
            content="note\n",
            tool_calls=(
                ToolCall("n", "write_file", json.dumps({"path": _NOTE + "\x00x", "content": good})),
                ToolCall("r", "read_file", json.dumps({"path": _NOTE})),
                ToolCall("s", "write_file", json.dumps({"path": _NOTE, "content": good})),
            ),
            input_tokens=1,
            output_tokens=1,
        ),
        ModelReply(content="note\n", input_tokens=1, output_tokens=1),
        ModelReply(content="note\n", input_tokens=1, output_tokens=1),
    ]
    outcome, _bridge, _model = _drive(tmp_path, f"Write {_NOTE}", RecordingModel(replies))
    assert outcome.error is None
    assert "SAFE" in (tmp_path / "out" / "note.md").read_text()


class _RestoreFails(RecordingBridge):
    def __init__(self, inner: LocalBridge, *, explode: bool) -> None:
        super().__init__(inner)
        self.explode = explode
        self.seen_bad = False

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        self.writes.append((path, content))
        if content.startswith(b"stub\n"):
            self.seen_bad = True
        if self.seen_bad and b"GOOD" in content:
            if self.explode:
                msg = "disk"
                raise OSError(msg)
            return False
        return await self.inner.write_file(path, content, append=append)


def _zip_bytes(member: str, payload: bytes, types: bytes | None = None) -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zipped:
        zipped.writestr("[Content_Types].xml", types or b"<Types></Types>")
        zipped.writestr(member, payload)
    return buf.getvalue()


def _corrupt_crc() -> bytes:
    raw = bytearray(_zip_bytes("xl/workbook.xml", b"<workbook/>"))
    raw[80] ^= 0xFF
    return bytes(raw)


def _broken_deflate() -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zipped:
        zipped.writestr("word/document.xml", b"<doc>hello world this is longer</doc>")
        zipped.writestr("[Content_Types].xml", b"<Types></Types>")
    raw = bytearray(buf.getvalue())
    sig = raw.find(b"PK\x03\x04")
    name_len, extra_len = struct.unpack_from("<HH", raw, sig + 26)
    compressed = struct.unpack_from("<I", raw, sig + 18)[0]
    start = sig + 30 + name_len + extra_len
    raw[start : start + compressed] = b"\xff" * compressed
    return bytes(raw)


def _ooxml_with_checks() -> bytes:
    member = "word/document.xml"
    types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        f'<Override PartName="/{member}" ContentType="application/xml"/>'
        "</Types>"
    ).encode()
    part = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        b"<w:t>UNIT 10 m + 2 m</w:t>"
        b"<w:t>SYMPY (x-1)*(x+1) == x**2 - 1</w:t>"
        b"<w:t>OBJECTIVE 0.4</w:t>"
        b"</w:document>"
    )
    return _zip_bytes(member, part, types)


def _flate_pdf() -> bytes:
    raw_text = b"UNIT 10 m + 2 m\nSYMPY (x-1)*(x+1) == x**2 - 1\nOBJECTIVE 0.4\n"
    compressor = zlib.compressobj(wbits=-15)
    raw = compressor.compress(raw_text) + compressor.flush()
    stream = f"<< /Length {len(raw)} /Filter /FlateDecode >>\nstream\n".encode() + raw + b"\nendstream\n"
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R >>\nendobj\n",
        b"4 0 obj\n" + stream + b"endobj\n",
    ]
    header = b"%PDF-1.4\n"
    body = b""
    offsets = [0]
    cursor = len(header)
    for obj in objects:
        offsets.append(cursor)
        body += obj
        cursor += len(obj)
    rows = "".join(f"{offset:010d} 00000 n \n" for offset in offsets[1:])
    xref = f"xref\n0 5\n0000000000 65535 f \n{rows}".encode()
    trailer = f"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{cursor}\n%%EOF\n".encode()
    return header + body + xref + trailer
