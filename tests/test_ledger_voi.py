import asyncio
import json
from pathlib import Path
from typing import Any

from ple_arena.harnesses.ledger_voi import HARNESS, LedgerVoiHarness
from ple_arena.harnesses.ledger_voi.tools import builtin_tools, openai_tool
from ple_arena.interface import Harness, HttpResult, Limits, McpServer, ModelReply, TaskMessage, ToolCall
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel

PDF_INSTRUCTION = "\nCompute sigma = 1000/2.\nUse units of MPa.\nTolerance \u00b10.1 MPa.\nWrite /app/report.pdf.\n"
_SCHEMA = {"type": "object", "properties": {}}
_BUILTINS = {"write_file", "read_file", "exec", "finish"}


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


def task() -> TaskMessage:
    return TaskMessage(instruction=PDF_INSTRUCTION, limits=Limits(agent_timeout_sec=21600))


def write_pdf(content: str) -> ToolCall:
    return ToolCall("write", "write_file", json.dumps({"path": "/app/report.pdf", "content": content}))


def exec_call(command: str, call_id: str) -> ToolCall:
    return ToolCall(call_id, "exec", json.dumps({"command": command}))


def harness(**kwargs: Any) -> LedgerVoiHarness:
    return LedgerVoiHarness(voi_threshold=0.05, voi_window=3, **kwargs)


def test_harness_is_selectable() -> None:
    assert isinstance(HARNESS, Harness)
    assert HARNESS.name == "ledger_voi"


def test_voi_stops_when_marginal_gain_falls_and_continues_while_value_rises(tmp_path: Path) -> None:
    flat = valid_pdf("0.40")
    rising = [valid_pdf(objective) for objective in ("0.40", "0.60", "0.90", "1.20")]
    stalled = ScriptedModel(
        [
            ModelReply(None, (write_pdf(flat.decode("ascii")),)),
            ModelReply(None, (write_pdf(flat.decode("ascii")),)),
            ModelReply(None, (write_pdf(valid_pdf("0.90").decode("ascii")),)),
            ModelReply(None, (write_pdf(valid_pdf("1.20").decode("ascii")),)),
        ]
    )
    stalled_dir = tmp_path / "stalled"
    stalled_dir.mkdir()
    stalled_bridge = LocalBridge(stalled_dir, task())
    stalled_outcome = asyncio.run(harness().run(task(), stalled_bridge, stalled, FakeClock()))
    assert stalled_outcome.error is None
    assert len(stalled.calls) == 2
    assert any(line.startswith("voi stop") and "gain=0 threshold=" in line for line in stalled_bridge.logs)
    assert (stalled_dir / "report.pdf").read_bytes() == flat

    climbed = ScriptedModel([ModelReply(None, (write_pdf(pdf.decode("ascii")),)) for pdf in rising])
    climbed_dir = tmp_path / "climbed"
    climbed_dir.mkdir()
    climbed_bridge = LocalBridge(climbed_dir, task())
    climbed_outcome = asyncio.run(harness().run(task(), climbed_bridge, climbed, FakeClock()))
    assert climbed_outcome.error is None
    assert len(climbed.calls) == 4
    assert not any(line.startswith("voi stop") for line in climbed_bridge.logs)
    assert (climbed_dir / "report.pdf").read_bytes() == rising[-1]


def test_relevance_ranking_puts_gate_tools_ahead_and_keeps_builtins(tmp_path: Path) -> None:
    repair = openai_tool("zz_repair_pdf", "rewrite an invalid pdf" + (" zzzz" * 10), _SCHEMA)
    tide = openai_tool("aaa_tide", "coastal tide table", _SCHEMA)
    weather = openai_tool("mmm_weather", "outdoor forecast" + (" zzzz" * 80), _SCHEMA)
    units = openai_tool("zz_supply_units", "add the missing unit", _SCHEMA)
    wide = _byte_size([*builtin_tools(), repair, tide, weather]) + 50
    tight = _byte_size([*builtin_tools(), repair, tide])
    assert _byte_size([*builtin_tools(), repair, weather]) > tight

    pdf_tools = _offered(
        tmp_path / "pdf",
        (repair, tide, weather),
        write_pdf("not a pdf"),
        wide,
    )
    pdf_names = _names(pdf_tools)
    assert set(pdf_names) >= _BUILTINS
    assert _byte_size(pdf_tools) <= wide
    extras = [name for name in pdf_names if name not in _BUILTINS]
    assert extras.index("zz_repair_pdf") < extras.index("aaa_tide")
    assert extras.index("zz_repair_pdf") < extras.index("mmm_weather")

    kept = _offered(tmp_path / "tight", (repair, tide, weather), write_pdf("not a pdf"), tight)
    kept_names = set(_names(kept))
    assert kept_names >= _BUILTINS
    assert "zz_repair_pdf" in kept_names
    assert "mmm_weather" not in kept_names
    assert _byte_size(kept) <= tight

    ranked = _offered(
        tmp_path / "units",
        (repair, units, tide, weather),
        write_pdf(pdf_bytes("sigma = 500\nobjective: 0.40\n").decode("ascii")),
        _byte_size([*builtin_tools(), repair, units, tide, weather]) + 50,
    )
    unit_extras = [name for name in _names(ranked) if name not in _BUILTINS]
    assert unit_extras.index("zz_supply_units") < unit_extras.index("zz_repair_pdf")


def test_history_floor_preserves_gate_failure_across_trimming(tmp_path: Path) -> None:
    replies = [
        ModelReply(
            None,
            (
                exec_call("printf EARLY-TOKEN-9f3c", "early"),
                write_pdf("not a pdf"),
            ),
        ),
        ModelReply(None, (exec_call("printf LATE-2", "late-2"),)),
        ModelReply(None, (exec_call("printf LATE-3", "late-3"),)),
        ModelReply(None, (exec_call("printf LATE-4", "late-4"),)),
    ]
    model = ScriptedModel(replies)
    work = tmp_path / "floor"
    work.mkdir()
    outcome = asyncio.run(harness(history_tail=4).run(task(), LocalBridge(work, task()), model, FakeClock()))
    assert outcome.error == "G=0; refused done"
    assert len(model.calls) == 4
    early = _contents(model.calls[1])
    assert any("EARLY-TOKEN-9f3c" in text for text in early)
    last = model.calls[-1]
    texts = _contents(last)
    assert all("EARLY-TOKEN-9f3c" not in text for text in texts)
    floor_at = next(index for index, text in enumerate(texts) if text.startswith("ledger-floor"))
    assert "gate-failure pdf invalid" in texts[floor_at]
    assert "objective" in texts[floor_at]
    assert len(last) - (floor_at + 1) <= 4


def _contents(messages: list[dict[str, Any]]) -> list[str]:
    return [str(message.get("content") or "") for message in messages]


def _names(tools: list[dict[str, Any]]) -> list[str]:
    return [tool["function"]["name"] for tool in tools]


def _byte_size(tools: list[dict[str, Any]]) -> int:
    return len(json.dumps(tools).encode("utf-8"))


def _offered(
    workdir: Path,
    tools: tuple[dict[str, Any], ...],
    first: ToolCall,
    budget: int,
) -> list[dict[str, Any]]:
    workdir.mkdir()
    message = task_with_tools()
    recorded = RecordingModel(
        ScriptedModel(
            [
                ModelReply(None, (first,)),
                ModelReply(None, (ToolCall("finish", "finish", "{}"),)),
            ]
        )
    )
    asyncio.run(harness(tool_budget=budget).run(message, ToolBridge(workdir, message, tools), recorded, FakeClock()))
    assert recorded.tools[1] is not None
    return recorded.tools[1]


def task_with_tools() -> TaskMessage:
    return TaskMessage(
        instruction=PDF_INSTRUCTION,
        limits=Limits(agent_timeout_sec=21600),
        mcp_servers=(McpServer("docs", "http://mcp.local/rpc"),),
    )


class ToolBridge(LocalBridge):
    def __init__(self, workdir: Path, message: TaskMessage, tools: tuple[dict[str, Any], ...]) -> None:
        super().__init__(workdir, message)
        self._tools = tools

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
            body_bytes = b'{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-03-26","capabilities":{}}}'
            return HttpResult(ok=True, status=200, headers={"Mcp-Session-Id": "sess"}, body=body_bytes)
        if rpc == "tools/list":
            listed = [
                {
                    "name": tool["function"]["name"],
                    "description": tool["function"]["description"],
                    "inputSchema": tool["function"]["parameters"],
                }
                for tool in self._tools
            ]
            encoded = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": listed}}).encode()
            return HttpResult(ok=True, status=200, headers={}, body=encoded)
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
