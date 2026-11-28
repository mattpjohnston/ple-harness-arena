import asyncio
import json
from pathlib import Path
from typing import Any

from ple_arena.harnesses.constraint_ledger import HARNESS as LEDGER
from ple_arena.harnesses.constraint_ledger.tools import TOOL_BUDGET as LEDGER_BUDGET
from ple_arena.harnesses.ledger_champion import HARNESS
from ple_arena.harnesses.ledger_champion.harness import MAX_TURNS
from ple_arena.harnesses.ledger_champion.tools import TOOL_BUDGET, builtin_tools, openai_tool, prune_tools
from ple_arena.interface import Harness, HttpResult, Limits, McpServer, ModelReply, Outcome, TaskMessage, ToolCall
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel

PDF_INSTRUCTION = (
    "\n"
    "Compute sigma = 1000/2.\n"
    "Use units of MPa.\n"
    "Tolerance \u00b10.1 MPa.\n"
    "code column phiMn\n"
    "budget 5000\n"
    "Write /app/report.pdf.\n"
)
_FAILS_BEFORE_BEST = 5
_QUIET_AFTER_BEST = 4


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


def make_task(instruction: str = PDF_INSTRUCTION) -> TaskMessage:
    return TaskMessage(instruction=instruction, limits=Limits(agent_timeout_sec=21600))


def write_pdf(content: str, path: str = "/app/report.pdf") -> ToolCall:
    return ToolCall(id="write", name="write_file", arguments=json.dumps({"path": path, "content": content}))


def finish_call() -> ToolCall:
    return ToolCall(id="finish", name="finish", arguments="{}")


def call_text(messages: list[dict[str, Any]]) -> str:
    chunks: list[str] = []
    for message in messages:
        chunks.append(str(message.get("content") or ""))
        tool_calls = message.get("tool_calls")
        if tool_calls:
            chunks.append(json.dumps(tool_calls))
    return "\n".join(chunks)


def test_champion_is_selectable_and_constraint_ledger_is_unchanged() -> None:
    assert isinstance(HARNESS, Harness)
    assert HARNESS.name == "ledger_champion"
    assert LEDGER.name == "constraint_ledger"
    assert HARNESS is not LEDGER
    assert LEDGER_BUDGET == 32_768
    assert TOOL_BUDGET == 8_192


def test_stall_stops_after_four_quiet_turns_once_a_best_exists(tmp_path: Path) -> None:
    task = make_task()
    bridge = LocalBridge(tmp_path, task)
    bad = ModelReply(content=None, tool_calls=(write_pdf("not a pdf"),))
    seal = ModelReply(content=None, tool_calls=(write_pdf(valid_pdf("0.40").decode("ascii")),))
    quiet = ModelReply(content=None, tool_calls=(write_pdf(valid_pdf("0.20").decode("ascii")),))
    replies = [bad] * _FAILS_BEFORE_BEST + [seal] + [quiet] * _QUIET_AFTER_BEST
    model = ScriptedModel(replies)
    outcome = asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))
    assert len(model.calls) == _FAILS_BEFORE_BEST + 1 + _QUIET_AFTER_BEST
    assert (tmp_path / "report.pdf").read_bytes() == valid_pdf("0.40")
    assert outcome.error is None
    assert bridge.logs.count("stall stop") == 1


def test_keeps_calling_while_the_objective_rises(tmp_path: Path) -> None:
    task = make_task()
    bridge = LocalBridge(tmp_path, task)
    objectives = ("0.40", "0.50", "0.60", "0.70", "0.80", "0.90", "1.00")
    replies = [
        ModelReply(content=None, tool_calls=(write_pdf(valid_pdf(objective).decode("ascii")),))
        for objective in objectives
    ]
    replies.append(ModelReply(content=None, tool_calls=(finish_call(),)))
    model = ScriptedModel(replies)
    outcome = asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))
    assert len(model.calls) == len(replies)
    assert (tmp_path / "report.pdf").read_bytes() == valid_pdf("1.00")
    assert outcome.error is None
    assert "stall stop" not in bridge.logs


def test_history_floor_keeps_gate_failure_name_and_detail(tmp_path: Path) -> None:
    task = make_task()
    bridge = LocalBridge(tmp_path, task)
    first = ModelReply(content="EARLYMARKER", tool_calls=(write_pdf("not a pdf"),))
    later = ModelReply(content="later", tool_calls=(write_pdf("not a pdf"),))
    model = ScriptedModel([first, *([later] * (MAX_TURNS - 1))])
    outcome = asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))
    assert len(model.calls) == MAX_TURNS
    assert outcome.error == "G=0; refused done"
    last = call_text(model.calls[-1])
    assert "EARLYMARKER" not in last
    assert "pdf=fail invalid" in last
    assert "unsealed" in last
    assert "best objective=none" in last
    assert any("EARLYMARKER" in call_text(call) for call in model.calls[:-1])


def test_tool_cap_keeps_builtins_and_fills_richest_first() -> None:
    rich = openai_tool(
        "rich",
        "c" * 5500,
        {
            "type": "object",
            "properties": {"expr": {"type": "string"}, "unit": {"type": "string"}},
            "required": ["expr"],
        },
    )
    empties = [openai_tool(f"e{index}", "z", {"type": "object", "properties": {}}) for index in range(40)]
    blob = openai_tool("blob", "b" * 50_000, {"type": "object", "properties": {"p": {"type": "string"}}})
    kept = prune_tools([*builtin_tools(), blob, rich, *empties])
    names = [tool["function"]["name"] for tool in kept]
    assert len(json.dumps(kept).encode()) <= TOOL_BUDGET
    assert names[:4] == ["write_file", "read_file", "exec", "finish"]
    assert "rich" in names
    assert "blob" not in names
    write = next(tool for tool in kept if tool["function"]["name"] == "write_file")
    assert set(write["function"]["parameters"]["properties"]) >= {"path", "content"}
    execute = next(tool for tool in kept if tool["function"]["name"] == "exec")
    assert "command" in execute["function"]["parameters"]["properties"]
    kept_rich = next(tool for tool in kept if tool["function"]["name"] == "rich")
    assert set(kept_rich["function"]["parameters"]["properties"]) == {"expr", "unit"}
    assert len(kept_rich["function"]["description"]) == 5500


def test_run_sends_a_catalogue_under_the_cap(tmp_path: Path) -> None:
    task = TaskMessage(
        instruction=PDF_INSTRUCTION,
        limits=Limits(agent_timeout_sec=21600),
        mcp_servers=(McpServer(name="docs", url="http://mcp.local/rpc"),),
    )
    bridge = CatalogueBridge(tmp_path, task)
    content = valid_pdf("0.40").decode("ascii")
    reply = ModelReply(content=None, tool_calls=(write_pdf(content), finish_call()))
    recorder = RecordingModel(ScriptedModel([reply]))
    outcome = asyncio.run(HARNESS.run(task, bridge, recorder, FakeClock()))
    assert outcome.error is None
    tools = recorder.tools[0]
    assert tools is not None
    assert len(json.dumps(tools).encode()) <= TOOL_BUDGET
    names = {tool["function"]["name"] for tool in tools}
    assert {"write_file", "read_file", "exec", "finish"} <= names
    assert "tool_0" not in names
    write = next(tool for tool in tools if tool["function"]["name"] == "write_file")
    assert set(write["function"]["parameters"]["properties"]) >= {"path", "content"}


def test_raised_model_complete_does_not_crash_the_run(tmp_path: Path) -> None:
    task = make_task()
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
    retried = asyncio.run(HARNESS.run(task, LocalBridge(retry_dir, task), RetryThenFinish(), FakeClock()))
    assert isinstance(retried, Outcome)
    assert retried.error is None
    assert (retry_dir / "report.pdf").read_bytes() == valid_pdf("0.40")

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
    kept = asyncio.run(HARNESS.run(task, LocalBridge(kept_dir, task), SealThenFail(), FakeClock()))
    assert isinstance(kept, Outcome)
    assert kept.error is None
    assert (kept_dir / "report.pdf").read_bytes() == valid_pdf("0.40")


class CatalogueBridge(LocalBridge):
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
        rpc = payload.get("method") if isinstance(payload, dict) else None
        if rpc == "initialize":
            return HttpResult(
                ok=True,
                status=200,
                headers={"Mcp-Session-Id": "sess"},
                body=b'{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-03-26","capabilities":{}}}',
            )
        if rpc == "tools/list":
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
