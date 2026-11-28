import asyncio
import json
from pathlib import Path
from typing import Any

from ple_arena.harnesses.constraint_ledger import HARNESS, ConstraintLedgerHarness
from ple_arena.harnesses.constraint_ledger.harness import MAX_TURNS
from ple_arena.harnesses.constraint_ledger.tools import TOOL_BUDGET, openai_tool, prune_tools
from ple_arena.interface import (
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

_ACCEPT = "application/json, text/event-stream"
INSTRUCTION = (
    "\n"
    "Compute sigma = 1000/2.\n"
    "Use units of MPa.\n"
    "Tolerance \u00b10.1 MPa.\n"
    "code column phiMn\n"
    "budget 5000\n"
    "Write /app/report.pdf and /app/report.xlsx.\n"
)
PDF_INSTRUCTION = (
    "\n"
    "Compute sigma = 1000/2.\n"
    "Use units of MPa.\n"
    "Tolerance \u00b10.1 MPa.\n"
    "code column phiMn\n"
    "budget 5000\n"
    "Write /app/report.pdf.\n"
)


def pdf_bytes(body: str) -> bytes:
    stream = body.encode("ascii")
    length = str(len(stream)).encode("ascii")
    return (
        b"%PDF-1.4\n1 0 obj\n<< /Length "
        + length
        + b" >>\nstream\n"
        + stream
        + b"\nendstream\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
    )


def valid_pdf(objective: str) -> bytes:
    return pdf_bytes(f"sigma = 500\nMPa\nobjective: {objective}\n")


def make_task(instruction: str = INSTRUCTION) -> TaskMessage:
    return TaskMessage(instruction=instruction, limits=Limits(agent_timeout_sec=21600))


def write_pdf(content: str, path: str = "/app/report.pdf") -> ToolCall:
    return ToolCall(id="write", name="write_file", arguments=json.dumps({"path": path, "content": content}))


def finish_call() -> ToolCall:
    return ToolCall(id="finish", name="finish", arguments="{}")


def scripted(*replies: ModelReply) -> ScriptedModel:
    queued = list(replies) if replies else [ModelReply(content="")]
    last = queued[-1]
    while len(queued) < MAX_TURNS:
        queued.append(last)
    return ScriptedModel(queued)


def test_harness_satisfies_protocol() -> None:
    assert isinstance(HARNESS, Harness)
    assert HARNESS.name == "constraint_ledger"


def test_ledger_is_carried_on_the_first_turn(tmp_path: Path) -> None:
    task = make_task()
    bridge = LocalBridge(tmp_path, task)
    model = scripted(ModelReply(content="ok"))
    asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))
    ledger_line = next(line for line in bridge.logs if line.startswith("ledger "))
    assert "MPa" in ledger_line
    assert "phiMn" in ledger_line
    assert "5000" in ledger_line
    assert "21600" in ledger_line
    ledger_text = ledger_line.removeprefix("ledger ")
    assert ledger_text in model.calls[0][0]["content"]
    second = "\n".join(str(message.get("content") or "") for message in model.calls[1])
    assert "MPa" in second
    assert "phiMn" in second


def test_incomplete_deliverable_blocks_done(tmp_path: Path) -> None:
    task = make_task()
    bridge = LocalBridge(tmp_path, task)
    reply = ModelReply(content=None, tool_calls=(write_pdf("not a pdf"), finish_call()))
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(reply), FakeClock()))
    assert outcome.error == "G=0; refused done"
    assert "refused done" in bridge.logs
    assert any(line.startswith("gates ") and "g=0" in line and "pdf=fail" in line for line in bridge.logs)
    assert all(not line.startswith("sealed ") for line in bridge.logs)


def test_missing_xlsx_blocks_done_even_when_pdf_passes(tmp_path: Path) -> None:
    task = make_task()
    bridge = LocalBridge(tmp_path, task)
    content = valid_pdf("0.40").decode("ascii")
    reply = ModelReply(content=None, tool_calls=(write_pdf(content), finish_call()))
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(reply), FakeClock()))
    assert outcome.error
    assert any("pdf=pass" in line and "xlsx=fail" in line for line in bridge.logs)


def test_seal_then_monotonic_checkpoint(tmp_path: Path) -> None:
    task = make_task(PDF_INSTRUCTION)
    bridge = LocalBridge(tmp_path, task)
    pdf40 = valid_pdf("0.40")
    pdf70 = valid_pdf("0.70")
    pdf20 = valid_pdf("0.20")
    replies = (
        ModelReply(content=None, tool_calls=(write_pdf(pdf40.decode("ascii")),)),
        ModelReply(content=None, tool_calls=(write_pdf(pdf70.decode("ascii")),)),
        ModelReply(content=None, tool_calls=(write_pdf(pdf20.decode("ascii")),)),
        ModelReply(content=None, tool_calls=(finish_call(),)),
    )
    model = scripted(*replies)
    outcome = asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))
    assert outcome.error is None
    assert (tmp_path / "report.pdf").read_bytes() == pdf70
    assert (tmp_path / "report.pdf").read_bytes() != pdf20
    assert "sealed objective=0.4 seal_by=5400 elapsed=0" in bridge.logs
    assert "checkpoint accept objective=0.7" in bridge.logs
    rejects = [line for line in bridge.logs if line.startswith("checkpoint reject")]
    assert rejects == ["checkpoint reject objective=0.2"]
    assert "refused done" not in bridge.logs
    assert len(bridge.usage_records) == len(model.calls)


def test_pruned_mcp_tools_stay_under_500kb(tmp_path: Path) -> None:
    task = TaskMessage(
        instruction=INSTRUCTION,
        limits=Limits(agent_timeout_sec=21600),
        mcp_servers=(McpServer(name="docs", url="http://mcp.local/rpc"),),
    )
    bridge = CatalogueBridge(tmp_path, task)
    recorder = RecordingModel(scripted(ModelReply(content=None, tool_calls=(finish_call(),))))
    asyncio.run(HARNESS.run(task, bridge, recorder, FakeClock()))
    tools = recorder.tools[0]
    assert tools is not None
    assert len(json.dumps(tools).encode("utf-8")) <= 500_000
    assert any(tool["function"]["name"] == "write_file" for tool in tools)
    assert bridge.listed_session == "sess"
    assert bridge.listed_version == "2025-03-26"
    assert _ACCEPT in bridge.accepts


def test_wheels_stage_outside_workdir_once(tmp_path: Path) -> None:
    source = tmp_path / "wheels"
    source.mkdir()
    payload = b"constraint-ledger-demo-wheel"
    (source / "demo.whl").write_bytes(payload)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    task = make_task()
    bridge = CountingBridge(scratch, task)
    harness = ConstraintLedgerHarness(wheel_source=source)
    reply = ModelReply(content=None, tool_calls=(finish_call(),))
    for _ in range(2):
        asyncio.run(harness.run(task, bridge, scripted(reply), FakeClock()))
    assert bridge.written.count("/tmp/.wheels/demo.whl") == 1
    assert (scratch / "tmp" / ".wheels" / "demo.whl").read_bytes() == payload
    assert not any(path.startswith("/app") and path.endswith(".whl") for path in bridge.written)


def test_seal_after_the_window_is_marked_late(tmp_path: Path) -> None:
    task = make_task(PDF_INSTRUCTION)
    bridge = LocalBridge(tmp_path, task)
    clock = FakeClock(budget_sec=21600)
    clock.advance(5401)
    content = valid_pdf("0.40").decode("ascii")
    reply = ModelReply(content=None, tool_calls=(write_pdf(content),))
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(reply), clock))
    assert outcome.error is None
    assert any(line.startswith("sealed ") and "seal_by=5400" in line and "late" in line for line in bridge.logs)


def test_unit_token_must_appear_in_the_deliverable(tmp_path: Path) -> None:
    task = make_task(PDF_INSTRUCTION)
    bridge = LocalBridge(tmp_path, task)
    content = pdf_bytes("sigma = 500\nobjective: 0.40\n").decode("ascii")
    reply = ModelReply(content=None, tool_calls=(write_pdf(content), finish_call()))
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(reply), FakeClock()))
    assert outcome.error == "G=0; refused done"
    assert any("pdf=pass" in line and "units=fail" in line for line in bridge.logs)
    assert all(not line.startswith("sealed ") for line in bridge.logs)


def test_failed_gate_and_rollback_reach_the_next_turn(tmp_path: Path) -> None:
    task = make_task(PDF_INSTRUCTION)
    bridge = LocalBridge(tmp_path, task)
    good = valid_pdf("0.70").decode("ascii")
    replies = (
        ModelReply(content=None, tool_calls=(write_pdf(good),)),
        ModelReply(content=None, tool_calls=(write_pdf("not a pdf"), finish_call())),
        ModelReply(content=None, tool_calls=(finish_call(),)),
    )
    model = ScriptedModel(replies)
    outcome = asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))
    assert outcome.error is None
    seen = "\n".join(str(message.get("content") or "") for message in model.calls[2] if message.get("role") == "tool")
    assert "g=0" in seen
    assert "pdf=fail" in seen
    assert "rollback" in seen
    assert "refused done" in seen


def test_large_catalogue_is_trimmed_below_the_budget() -> None:
    tools: list[dict[str, Any]] = []
    while len(json.dumps(tools).encode()) < 500_000:
        tools.append(openai_tool(f"t{len(tools)}", "x" * 400, {"type": "object", "properties": {}}))
    raw = len(json.dumps(tools).encode())
    kept = prune_tools(tools)
    size = len(json.dumps(kept).encode())
    assert raw >= 500_000
    assert TOOL_BUDGET <= 500_000 // 4
    assert size <= TOOL_BUDGET
    assert size * 4 <= raw


def test_raised_model_complete_does_not_crash_the_run(tmp_path: Path) -> None:
    task = make_task(PDF_INSTRUCTION)
    good = valid_pdf("0.40").decode("ascii")

    class RetryThenFinish:
        def __init__(self) -> None:
            self.calls = 0

        async def complete(
            self,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
            **options: Any,
        ) -> ModelReply:
            del messages, tools, options
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("provider down")
            if self.calls == 2:
                return ModelReply(content=None, tool_calls=(write_pdf(good),))
            return ModelReply(content=None, tool_calls=(finish_call(),))

    retry_dir = tmp_path / "retry"
    retry_dir.mkdir()
    retry = RetryThenFinish()
    retried = asyncio.run(HARNESS.run(task, LocalBridge(retry_dir, task), retry, FakeClock()))
    assert isinstance(retried, Outcome)
    assert retried.error is None
    assert (tmp_path / "retry" / "report.pdf").read_bytes() == valid_pdf("0.40")

    class SealThenFail:
        def __init__(self) -> None:
            self.calls = 0

        async def complete(
            self,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
            **options: Any,
        ) -> ModelReply:
            del messages, tools, options
            self.calls += 1
            if self.calls == 1:
                return ModelReply(content=None, tool_calls=(write_pdf(good),))
            raise RuntimeError("provider down")

    kept_dir = tmp_path / "kept"
    kept_dir.mkdir()
    sealed = SealThenFail()
    kept = asyncio.run(HARNESS.run(task, LocalBridge(kept_dir, task), sealed, FakeClock()))
    assert isinstance(kept, Outcome)
    assert kept.error is None
    assert (tmp_path / "kept" / "report.pdf").read_bytes() == valid_pdf("0.40")


def test_sympy_rejects_a_value_outside_tolerance(tmp_path: Path) -> None:
    task = make_task(PDF_INSTRUCTION)
    bridge = LocalBridge(tmp_path, task)
    content = pdf_bytes("sigma = 1\nMPa\nobjective: 0.40\n").decode("ascii")
    reply = ModelReply(content=None, tool_calls=(write_pdf(content), finish_call()))
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(reply), FakeClock()))
    assert outcome.error == "G=0; refused done"
    assert any("pdf=pass" in line and "sympy=fail" in line for line in bridge.logs)
    assert all(not line.startswith("sealed ") for line in bridge.logs)


class CatalogueBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage) -> None:
        super().__init__(workdir, task)
        self.listed_session: str | None = None
        self.listed_version: str | None = None
        self.accepts: list[str] = []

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
        rpc = payload.get("method") if isinstance(payload, dict) else None
        accept = (headers or {}).get("Accept", "")
        self.accepts.append(accept)
        if rpc == "initialize":
            return HttpResult(
                ok=True,
                status=200,
                headers={"Mcp-Session-Id": "sess"},
                body=b'{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-03-26","capabilities":{}}}',
            )
        if rpc == "tools/list":
            self.listed_session = (headers or {}).get("Mcp-Session-Id")
            self.listed_version = (headers or {}).get("MCP-Protocol-Version")
            tools = [
                {
                    "name": f"tool_{index}",
                    "description": "x" * 20_000,
                    "inputSchema": {"type": "object", "properties": {}},
                }
                for index in range(40)
            ]
            listed = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": tools}}).encode()
            return HttpResult(ok=True, status=200, headers={}, body=listed)
        return HttpResult(ok=True, status=200, headers={}, body=b"{}")


class CountingBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage) -> None:
        super().__init__(workdir, task)
        self.written: list[str] = []

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        self.written.append(path)
        return await super().write_file(path, content, append=append)


class RecordingModel:
    def __init__(self, inner: ScriptedModel) -> None:
        self.inner = inner
        self.tools: list[list[dict[str, Any]] | None] = []

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> ModelReply:
        self.tools.append(tools)
        return await self.inner.complete(messages, tools, **options)
