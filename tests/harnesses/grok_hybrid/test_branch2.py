"""Catalogue pruning, the 1.5 hour baseline, and the cancel flush."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from ple_arena.harnesses.grok_hybrid import HARNESS
from ple_arena.harnesses.grok_hybrid.heartbeat import (
    CANCEL_FLUSH_SEC,
    CANCEL_WINDOW_SEC,
    DONE_RESERVE_SEC,
    HEARTBEAT_SEC,
    PROXY_IDLE_SEC,
)
from ple_arena.interface import HttpResult, McpServer, TaskMessage, ToolCall
from ple_arena.testing import FakeClock, LocalBridge, ModelReply

_GOOD = "Reaction is 12.5 kN.\n"
_BAD = "Draft pending diagnostic review.\n"
_VALVE = "Export the valve schedule for the mechanical room."


class RecordingModel:
    def __init__(self, replies: list[ModelReply]) -> None:
        self._replies = replies
        self.calls: list[list[dict[str, Any]]] = []
        self.tools: list[list[dict[str, Any]] | None] = []
        self.options: list[dict[str, Any]] = []

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> ModelReply:
        self.calls.append(list(messages))
        self.tools.append(tools)
        self.options.append(options)
        return self._replies[len(self.calls) - 1]


class StepClock:
    """Sleeps block until the test releases them, so a heartbeat can be observed."""

    def __init__(self, budget: float = 21600) -> None:
        self.now = 0.0
        self.budget = budget
        self.requested: list[float] = []
        self._pending: asyncio.Future[None] | None = None

    def elapsed(self) -> float:
        return self.now

    def remaining(self) -> float | None:
        return max(0.0, self.budget - self.now)

    async def sleep(self, seconds: float) -> None:
        self.requested.append(seconds)
        self._pending = asyncio.get_running_loop().create_future()
        await self._pending
        self.now += max(0.0, seconds)
        self._pending = None

    def release(self) -> None:
        pending = self._pending
        if pending is not None and not pending.done():
            pending.set_result(None)


class HoldModel:
    def __init__(self, replies: list[ModelReply], clock: StepClock | None = None) -> None:
        self._replies = replies
        self.clock = clock
        self.hold = asyncio.Event()
        self.options: list[dict[str, Any]] = []
        self.n = 0

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> ModelReply:
        del messages, tools
        self.options.append(options)
        self.n += 1
        reply = self._replies[self.n - 1]
        if self.n < len(self._replies):
            return reply
        if self.clock is not None:
            self.clock.now = self.clock.budget
        await self.hold.wait()
        return reply


class CatalogueBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage, tools: list[dict[str, Any]], call_text: str) -> None:
        super().__init__(workdir, task)
        self._tools = tools
        self._call_text = call_text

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
            result = {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "serverInfo": {"name": "apps", "version": "0"},
            }
            return _rpc_ok(payload, result, {"Mcp-Session-Id": "test"})
        if rpc == "notifications/initialized":
            return HttpResult(ok=True, status=202, body=b"")
        if rpc == "tools/list":
            return _rpc_ok(payload, {"tools": self._tools})
        if rpc == "tools/call":
            return _rpc_ok(payload, {"content": [{"type": "text", "text": self._call_text}]})
        return HttpResult(ok=False, error=f"unexpected {rpc}")


def _rpc_ok(payload: dict[str, Any], result: dict[str, Any], headers: dict[str, str] | None = None) -> HttpResult:
    body = json.dumps({"jsonrpc": "2.0", "id": payload.get("id"), "result": result}).encode()
    return HttpResult(ok=True, status=200, headers=headers or {}, body=body)


def _fat_tools() -> tuple[list[dict[str, Any]], int]:
    description = "Spare pump index entry. " * 100
    filler = [
        {
            "name": f"unused_{index:03d}",
            "description": description,
            "inputSchema": {"type": "object", "properties": {}},
        }
        for index in range(180)
    ]
    valve = {
        "name": "valve_export",
        "description": _VALVE,
        "inputSchema": {"type": "object", "properties": {}},
    }
    tools = [*filler[:90], valve, *filler[90:]]
    return tools, len(json.dumps(tools).encode())


def _write(path: str, content: str, call_id: str) -> ModelReply:
    return ModelReply(
        content=None,
        tool_calls=(ToolCall(id=call_id, name="write_file", arguments=json.dumps({"path": path, "content": content})),),
        input_tokens=3,
        output_tokens=2,
        model="scripted",
    )


def _finish(call_id: str) -> ModelReply:
    return ModelReply(
        content=None,
        tool_calls=(ToolCall(id=call_id, name="finish", arguments=json.dumps({"summary": "done"})),),
        input_tokens=1,
        output_tokens=1,
        model="scripted",
    )


def _tool_names(tools: list[dict[str, Any]] | None) -> set[str]:
    names: set[str] = set()
    for tool in tools or []:
        function = tool.get("function")
        if isinstance(function, dict) and isinstance(function.get("name"), str):
            names.add(function["name"])
    return names


def _mcp_task(instruction: str) -> TaskMessage:
    return TaskMessage(
        instruction=instruction,
        mcp_servers=(McpServer(name="apps", url="http://127.0.0.1:9/mcp/"),),
    )


def test_pruning_keeps_the_matching_tool_and_drops_the_fat_catalogue(tmp_path: Path) -> None:
    tools, full_bytes = _fat_tools()
    assert full_bytes > 400_000
    task = _mcp_task("Use the valve schedule tool and write /app/valve.json with tag and count.")
    bridge = CatalogueBridge(tmp_path, task, tools, "tag V-14 count 6")
    model = RecordingModel([ModelReply(content='{"tag": "V-14", "count": 6}\n', input_tokens=4, output_tokens=2)])

    asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))

    sent = model.tools[0]
    assert sent is not None
    names = _tool_names(sent)
    assert "mcp_apps__valve_export" in names
    assert "unused_000" not in names
    assert len(json.dumps(sent).encode()) < full_bytes * 0.1
    assert (tmp_path / "valve.json").read_text() == '{"tag": "V-14", "count": 6}\n'


def test_pruning_miss_still_reaches_the_tool_through_search(tmp_path: Path) -> None:
    tools, full_bytes = _fat_tools()
    task = _mcp_task("Write /app/out.json with today's weather.")
    bridge = CatalogueBridge(tmp_path, task, tools, "tag V-14 count 6")
    search = ModelReply(
        content=None,
        tool_calls=(ToolCall(id="s", name="search_catalogue", arguments=json.dumps({"query": "valve schedule"})),),
        input_tokens=2,
        output_tokens=2,
        model="scripted",
    )
    call = ModelReply(
        content=None,
        tool_calls=(ToolCall(id="c", name="mcp_apps__valve_export", arguments="{}"),),
        input_tokens=2,
        output_tokens=2,
        model="scripted",
    )
    done = ModelReply(content='{"weather": "clear"}\n', input_tokens=2, output_tokens=2, model="scripted")
    model = RecordingModel([search, call, done])

    asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))

    first = _tool_names(model.tools[0])
    assert "valve_export" not in first
    assert "search_catalogue" in first
    assert "unused_000" not in first
    assert len(json.dumps(model.tools[0]).encode()) < full_bytes * 0.1
    sent_back = json.dumps(model.calls[1])
    assert "valve_export" in sent_back
    assert "V-14" in json.dumps(model.calls[2])


def test_failing_overwrite_keeps_the_validated_baseline(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Write the calculation memo to memo.md.")
    model = RecordingModel([_write("memo.md", _GOOD, "a"), _write("memo.md", _BAD, "b"), _finish("c")])

    asyncio.run(HARNESS.run(task, LocalBridge(tmp_path, task), model, FakeClock(budget_sec=600)))

    assert (tmp_path / "memo.md").read_text() == _GOOD


def test_a_later_valid_write_replaces_the_baseline(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Write the calculation memo to memo.md.")
    better = "Reaction is 12.5 kN after the check.\n"
    model = RecordingModel([_write("memo.md", _GOOD, "a"), _write("memo.md", better, "b"), _finish("c")])

    asyncio.run(HARNESS.run(task, LocalBridge(tmp_path, task), model, FakeClock()))

    assert (tmp_path / "memo.md").read_text() == better


def test_past_the_deadline_without_a_baseline_still_accepts_a_write(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Write the calculation memo to memo.md.")
    clock = FakeClock()
    clock.advance(5400)
    model = RecordingModel([_write("memo.md", _GOOD, "a"), _finish("b")])

    asyncio.run(HARNESS.run(task, LocalBridge(tmp_path, task), model, clock))

    assert model.calls
    assert any("1.5 hour" in json.dumps(call) for call in model.calls)
    assert (tmp_path / "memo.md").read_text() == _GOOD


def test_an_existing_valid_file_survives_a_late_overwrite(tmp_path: Path) -> None:
    (tmp_path / "memo.md").write_text(_GOOD)
    task = TaskMessage(instruction="Write the calculation memo to memo.md.")
    clock = FakeClock()
    clock.advance(5400)
    model = RecordingModel([_write("memo.md", _BAD, "a"), _finish("b")])

    asyncio.run(HARNESS.run(task, LocalBridge(tmp_path, task), model, clock))

    assert (tmp_path / "memo.md").read_text() == _GOOD


def test_heartbeat_streams_before_the_proxy_cutoff(tmp_path: Path) -> None:
    assert HEARTBEAT_SEC < PROXY_IDLE_SEC
    clock = StepClock()
    task = TaskMessage(instruction="Write the calculation memo to memo.md.")
    reply = ModelReply(
        content=None,
        tool_calls=(
            ToolCall(id="w", name="write_file", arguments=json.dumps({"path": "memo.md", "content": _GOOD})),
            ToolCall(id="f", name="finish", arguments=json.dumps({"summary": "done"})),
        ),
        input_tokens=2,
        output_tokens=2,
        model="scripted",
    )
    model = HoldModel([reply])
    bridge = LocalBridge(tmp_path, task)

    async def drive() -> None:
        run = asyncio.create_task(HARNESS.run(task, bridge, model, clock))
        try:
            await _until(lambda: clock._pending is not None, run)
            assert clock.requested == [HEARTBEAT_SEC]
            assert model.options[0]["stream"] is True
            assert "heartbeat_sec" not in model.options[0]
            clock.release()
            await _until(lambda: "heartbeat" in bridge.logs, run)
            model.hold.set()
            await _release_until_done(clock, run)
        finally:
            await _cancel(run)

    asyncio.run(drive())
    assert (tmp_path / "memo.md").read_text() == _GOOD


def test_cancel_flush_keeps_the_baseline_within_ten_seconds(tmp_path: Path) -> None:
    assert CANCEL_FLUSH_SEC + DONE_RESERVE_SEC == CANCEL_WINDOW_SEC
    assert CANCEL_FLUSH_SEC < CANCEL_WINDOW_SEC
    clock = StepClock()
    task = TaskMessage(instruction="Write the calculation memo to memo.md.")
    model = HoldModel([_write("memo.md", _GOOD, "a"), _write("memo.md", _BAD, "b")], clock)
    bridge = LocalBridge(tmp_path, task)

    async def drive() -> None:
        run = asyncio.create_task(HARNESS.run(task, bridge, model, clock))
        try:
            await _until(lambda: clock._pending is not None, run)
            assert clock.requested == [CANCEL_FLUSH_SEC]
            clock.release()
            await _release_until_done(clock, run)
        finally:
            await _cancel(run)

    asyncio.run(drive())
    assert (tmp_path / "memo.md").read_text() == _GOOD
    assert clock.now == clock.budget + CANCEL_FLUSH_SEC


async def _until(ready: Any, run: asyncio.Task[object]) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 20
    while loop.time() < deadline:
        if ready():
            return
        if run.done():
            await run
            return
        await asyncio.sleep(0.05)
    if run.done():
        await run
        return
    msg = "timed out waiting for the harness"
    raise AssertionError(msg)


async def _cancel(run: asyncio.Task[object]) -> None:
    if run.done():
        return
    run.cancel()
    try:
        await run
    except asyncio.CancelledError:
        return


async def _release_until_done(clock: StepClock, run: asyncio.Task[object]) -> None:
    for _ in range(20):
        if run.done():
            await run
            return
        if clock._pending is not None and not clock._pending.done():
            clock.release()
        await asyncio.sleep(0)
    await asyncio.wait_for(run, timeout=2)
