from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib.util
import json
import os
import re
import socket
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import ModuleType
from typing import cast

import websockets
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed

from ple_arena.interface import (
    Bridge,
    Clock,
    HttpResult,
    Limits,
    ModelClient,
    ModelReply,
    Outcome,
    TaskMessage,
)
from ple_arena.serve.bridge import ProtocolBridge
from ple_arena.serve.model import StreamingModel
from ple_arena.serve.protocol import (
    CANCEL_FLUSH_SEC,
    CANCELLED,
    DEFAULT_MAX_WRITE_BYTES,
    EVALUATOR_CANCEL_WINDOW_SEC,
    MAX_FRAME_BYTES,
    MAX_IN_FLIGHT,
    ProtocolError,
)
from ple_arena.serve.server import _stop, listen, main
from ple_arena.testing import ScriptedModel

Reply = Callable[[dict[str, object]], Awaitable[dict[str, object] | None]]
_PING_WAIT_SEC = 21.5


def _task(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "type": "task",
        "protocol": 1,
        "session": "sess",
        "instruction": "do the work",
        "workdir": "/app",
        "limits": {
            "agent_timeout_sec": 21600,
            "exec_timeout_sec": 600,
            "max_output_bytes": 100_000,
            "max_write_bytes": DEFAULT_MAX_WRITE_BYTES,
        },
        "mcp_servers": [],
    }
    payload.update(overrides)
    return payload


def _object(raw: str) -> dict[str, object]:
    loaded: object = cast(object, json.loads(raw))
    if not isinstance(loaded, dict):
        raise AssertionError("frame is not an object")
    body: dict[str, object] = {}
    for key, value in loaded.items():
        if not isinstance(key, str):
            raise AssertionError("frame key is not a string")
        body[key] = value
    return body


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise AssertionError(value)
    return value


class _Harness:
    def __init__(self, body: Callable[[TaskMessage, Bridge, ModelClient, Clock], Awaitable[Outcome]]) -> None:
        self.name = "probe"
        self._body = body

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        return await self._body(task, bridge, model, clock)


class Evaluator:
    def __init__(self, port: int, reply: Reply) -> None:
        self._port = port
        self._reply = reply
        self.frames: list[dict[str, object]] = []
        self.sizes: list[int] = []
        self.terminal: dict[str, object] = {}
        self._socket: ClientConnection | None = None
        self._reader: asyncio.Task[None] | None = None
        self._workers: set[asyncio.Task[None]] = set()
        self._done = asyncio.Event()

    async def __aenter__(self) -> Evaluator:
        self._socket = await websockets.connect(
            f"ws://127.0.0.1:{self._port}",
            max_size=MAX_FRAME_BYTES,
            ping_interval=None,
            compression=None,
        )
        self._reader = asyncio.create_task(self._read())
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader
        for worker in list(self._workers):
            worker.cancel()
        socket = self._socket
        if socket is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(socket.close(), 2)

    async def close(self, code: int = 1000) -> None:
        socket = self._socket
        if socket is None:
            raise AssertionError("not connected")
        await socket.close(code=code)

    async def send(self, payload: dict[str, object] | str) -> None:
        socket = self._socket
        if socket is None:
            raise AssertionError("not connected")
        text = payload if isinstance(payload, str) else json.dumps(payload)
        await socket.send(text)

    async def finished(self, limit: float) -> dict[str, object]:
        await asyncio.wait_for(self._done.wait(), limit)
        return self.terminal

    def of_type(self, kind: str) -> list[dict[str, object]]:
        return [frame for frame in self.frames if frame.get("type") == kind]

    async def _read(self) -> None:
        socket = self._socket
        if socket is None:
            return
        async for raw in socket:
            if not isinstance(raw, str):
                continue
            self.sizes.append(len(raw.encode("utf-8")))
            frame = _object(raw)
            self.frames.append(frame)
            kind = frame.get("type")
            if kind in {"done", "error"}:
                self.terminal = frame
                self._done.set()
                return
            if kind in {"log", "usage"}:
                continue
            worker = asyncio.create_task(self._answer(frame))
            self._workers.add(worker)
            worker.add_done_callback(self._workers.discard)

    async def _answer(self, frame: dict[str, object]) -> None:
        reply = await self._reply(frame)
        socket = self._socket
        if reply is not None and socket is not None and not self._done.is_set():
            await socket.send(json.dumps(reply))


def _result(ident: object, **fields: object) -> dict[str, object]:
    return {"type": "result", "id": ident, **fields}


async def _ok_exec(frame: dict[str, object]) -> dict[str, object]:
    return _result(frame.get("id"), exit_code=0, output="ok", truncated=False, timed_out=False)


async def _serve(harness: _Harness) -> tuple[object, int]:
    server = await listen("127.0.0.1", 0, harness, ScriptedModel([]))
    sockets = server.sockets
    if not sockets:
        raise AssertionError("server has no socket")
    return server, sockets[0].getsockname()[1]


async def _close(server: object) -> None:
    closer = getattr(server, "close", None)
    waiter = getattr(server, "wait_closed", None)
    if closer is None or waiter is None:
        raise AssertionError("not a server")
    closer()
    await waiter()


def test_at_most_eight_requests_are_in_flight() -> None:
    asyncio.run(_eight())


async def _eight() -> None:
    current = 0
    high = 0
    arrived = asyncio.Event()
    release = asyncio.Event()
    lock = asyncio.Lock()

    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model, clock

        async def one(index: int) -> None:
            await bridge.exec(f"echo {index}", timeout_sec=30)

        await asyncio.gather(*(one(index) for index in range(MAX_IN_FLIGHT + 4)))
        return Outcome(final_message="twelve execs")

    async def reply(frame: dict[str, object]) -> dict[str, object]:
        nonlocal current, high
        async with lock:
            current += 1
            high = max(high, current)
            if current >= MAX_IN_FLIGHT:
                arrived.set()
        await release.wait()
        async with lock:
            current -= 1
        return await _ok_exec(frame)

    server, port = await _serve(_Harness(body))
    try:
        async with Evaluator(port, reply) as evaluator:
            await evaluator.send(_task())
            await asyncio.wait_for(arrived.wait(), 5)
            await asyncio.sleep(0.2)
            assert high == MAX_IN_FLIGHT
            release.set()
            terminal = await evaluator.finished(5)
        assert terminal.get("type") == "done"
        assert len(evaluator.of_type("exec")) == MAX_IN_FLIGHT + 4
        assert high == MAX_IN_FLIGHT
    finally:
        await _close(server)


def test_large_write_is_chunked_and_frames_fit() -> None:
    asyncio.run(_chunked())


async def _chunked() -> None:
    payload = b"a" * DEFAULT_MAX_WRITE_BYTES + b"bc"
    seen: list[tuple[bool, bytes]] = []

    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model, clock
        wrote = await bridge.write_file("/app/out/blob.bin", payload, append=False)
        return Outcome(final_message="wrote" if wrote else "failed")

    async def reply(frame: dict[str, object]) -> dict[str, object]:
        encoded = _text(frame.get("content_b64"))
        raw = base64.standard_b64decode(encoded)
        append = frame.get("append") is True
        seen.append((append, raw))
        assert len(raw) <= DEFAULT_MAX_WRITE_BYTES
        return _result(frame.get("id"), ok=True, size=len(raw))

    server, port = await _serve(_Harness(body))
    try:
        async with Evaluator(port, reply) as evaluator:
            await evaluator.send(_task())
            terminal = await evaluator.finished(5)
        assert terminal.get("final_message") == "wrote"
        assert [flag for flag, _raw in seen] == [False, True]
        assert b"".join(raw for _flag, raw in seen) == payload
        assert seen[0][1] == b"a" * DEFAULT_MAX_WRITE_BYTES
        assert all(size <= MAX_FRAME_BYTES for size in evaluator.sizes)
    finally:
        await _close(server)


def test_empty_write_is_one_frame() -> None:
    asyncio.run(_empty_write())


async def _empty_write() -> None:
    seen: list[str] = []

    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model, clock
        wrote = await bridge.write_file("/app/out/empty.txt", b"", append=False)
        return Outcome(final_message="empty" if wrote else "failed")

    async def reply(frame: dict[str, object]) -> dict[str, object]:
        seen.append(_text(frame.get("content_b64")))
        return _result(frame.get("id"), ok=True, size=0)

    server, port = await _serve(_Harness(body))
    try:
        async with Evaluator(port, reply) as evaluator:
            await evaluator.send(_task())
            terminal = await evaluator.finished(5)
        assert terminal.get("final_message") == "empty"
        assert seen == [""]
    finally:
        await _close(server)


def test_frame_over_sixteen_mib_is_rejected() -> None:
    asyncio.run(_huge_frame())


async def _huge_frame() -> None:
    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, bridge, model, clock
        await asyncio.sleep(30)
        return Outcome(final_message="late")

    server, port = await _serve(_Harness(body))
    try:
        socket = await websockets.connect(
            f"ws://127.0.0.1:{port}",
            max_size=None,
            ping_interval=None,
            compression=None,
        )
        try:
            await socket.send("x" * (MAX_FRAME_BYTES + 1))
            try:
                await asyncio.wait_for(socket.recv(), 2)
            except ConnectionClosed as exc:
                close = exc.rcvd
                assert close is not None
                assert close.code == 1009
            else:
                raise AssertionError("oversized frame was accepted")
        finally:
            transport = getattr(socket, "transport", None)
            abort = getattr(transport, "abort", None)
            if abort is not None:
                with contextlib.suppress(Exception):
                    abort()
    finally:
        await _close(server)


def test_server_sends_no_pings() -> None:
    asyncio.run(_pings())


async def _pings() -> None:
    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, bridge, model, clock
        await asyncio.sleep(30)
        return Outcome(final_message="late")

    server, port = await _serve(_Harness(body))
    try:
        socket = await websockets.connect(
            f"ws://127.0.0.1:{port}",
            ping_interval=None,
            compression=None,
        )
        connections = getattr(server, "connections", None)
        if not isinstance(connections, set) or not connections:
            raise AssertionError("expected a live server connection")
        live = next(iter(connections))
        assert getattr(live, "ping_interval", "missing") is None
        await socket.close()
        opcodes = await _opcodes(port, _PING_WAIT_SEC)
        assert 0x9 not in opcodes
    finally:
        await _close(server)


def test_cancel_flush_when_the_harness_returns() -> None:
    asyncio.run(_cancel(sticky=False))


def test_cancel_flush_when_the_harness_sticks() -> None:
    asyncio.run(_cancel(sticky=True))


def test_cancel_done_lands_before_the_evaluator_closes() -> None:
    assert CANCEL_FLUSH_SEC < EVALUATOR_CANCEL_WINDOW_SEC
    asyncio.run(_cancel_window())


async def _cancel(*, sticky: bool) -> None:
    saw = asyncio.Event()

    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model
        result = await bridge.exec("sleep 100", timeout_sec=30)
        if sticky:
            await asyncio.sleep(3600)
            return Outcome(final_message="should not win")
        return Outcome(final_message=f"{result.exit_code}:{result.timed_out}:{clock.remaining()}:{result.output}")

    async def reply(frame: dict[str, object]) -> dict[str, object] | None:
        if frame.get("type") == "exec":
            saw.set()
            await asyncio.Event().wait()
        return None

    server, port = await _serve(_Harness(body))
    try:
        async with Evaluator(port, reply) as evaluator:
            await evaluator.send(_task())
            await asyncio.wait_for(saw.wait(), 5)
            started = time.monotonic()
            await evaluator.send({"type": "cancel", "reason": "timeout"})
            terminal = await evaluator.finished(15)
        elapsed = time.monotonic() - started
        assert terminal.get("type") == "done"
        message = _text(terminal.get("final_message"))
        if sticky:
            assert 9.0 <= elapsed <= 11.5, elapsed
            assert message != "should not win"
        else:
            assert elapsed < 2.0, elapsed
            assert message == f"124:True:0.0:{CANCELLED}"
    finally:
        await _close(server)


async def _cancel_window() -> None:
    saw = asyncio.Event()

    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model, clock
        await bridge.exec("sleep 100", timeout_sec=30)
        await asyncio.sleep(3600)
        return Outcome(final_message="should not win")

    async def reply(frame: dict[str, object]) -> dict[str, object] | None:
        if frame.get("type") == "exec":
            saw.set()
            await asyncio.Event().wait()
        return None

    server, port = await _serve(_Harness(body))
    try:
        async with Evaluator(port, reply) as evaluator:
            await evaluator.send(_task())
            await asyncio.wait_for(saw.wait(), 5)
            started = time.monotonic()
            await evaluator.send({"type": "cancel", "reason": "timeout"})
            terminal = await evaluator.finished(EVALUATOR_CANCEL_WINDOW_SEC)
        elapsed = time.monotonic() - started
        assert terminal.get("type") == "done"
        assert elapsed < EVALUATOR_CANCEL_WINDOW_SEC, elapsed
    finally:
        await _close(server)


def test_stalled_cleanup_still_sends_done_inside_the_window() -> None:
    asyncio.run(_stalled_cleanup())


async def _stalled_cleanup() -> None:
    saw = asyncio.Event()

    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model, clock
        try:
            await bridge.exec("sleep 100", timeout_sec=30)
            await asyncio.sleep(3600)
            return Outcome(final_message="should not win")
        finally:
            current = asyncio.current_task()
            if current is not None:
                while current.cancelling():
                    current.uncancel()
            await asyncio.sleep(2)

    async def reply(frame: dict[str, object]) -> dict[str, object] | None:
        if frame.get("type") == "exec":
            saw.set()
            await asyncio.Event().wait()
        return None

    server, port = await _serve(_Harness(body))
    try:
        async with Evaluator(port, reply) as evaluator:
            await evaluator.send(_task())
            await asyncio.wait_for(saw.wait(), 5)
            started = time.monotonic()
            await evaluator.send({"type": "cancel", "reason": "timeout"})
            terminal = await evaluator.finished(15)
        elapsed = time.monotonic() - started
        assert terminal.get("type") == "done"
        assert elapsed < EVALUATOR_CANCEL_WINDOW_SEC, elapsed
    finally:
        await _close(server)


def test_cancel_on_the_send_lock_does_not_deadlock() -> None:
    asyncio.run(_cancel_on_send_lock())


async def _cancel_on_send_lock() -> None:
    class _Gate:
        def __init__(self) -> None:
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self.frames: list[str] = []

        async def send(self, message: str) -> None:
            self.entered.set()
            await self.release.wait()
            self.frames.append(message)

    class _Clock:
        def cancel(self) -> None:
            return

    gate = _Gate()
    bridge = ProtocolBridge(gate, _Clock(), Limits())
    holder = asyncio.create_task(bridge.log("hold"))
    await asyncio.wait_for(gate.entered.wait(), 1)
    blocked = [
        asyncio.create_task(bridge.exec(f"echo blocked {index}", timeout_sec=30)) for index in range(MAX_IN_FLIGHT)
    ]
    for _ in range(20):
        await asyncio.sleep(0)
    for call in blocked:
        call.cancel()
    await asyncio.gather(*blocked, return_exceptions=True)
    gate.release.set()
    await holder
    follow = [asyncio.create_task(bridge.exec(f"echo after {index}", timeout_sec=30)) for index in range(MAX_IN_FLIGHT)]
    frames = await _exec_frames(gate.frames, "echo after ", MAX_IN_FLIGHT)
    for frame in frames:
        bridge.feed(
            json.dumps(
                {
                    "type": "result",
                    "id": frame["id"],
                    "exit_code": 0,
                    "output": "ok",
                    "truncated": False,
                    "timed_out": False,
                }
            )
        )
    await asyncio.wait_for(asyncio.gather(*follow), 1)
    blocked_commands = [
        json.loads(raw).get("command")
        for raw in gate.frames
        if json.loads(raw).get("command", "").startswith("echo blocked")
    ]
    assert blocked_commands == []
    assert len(frames) == MAX_IN_FLIGHT


async def _exec_frames(frames: list[str], prefix: str, count: int) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    seen: set[str] = set()
    for _ in range(50):
        for raw in frames:
            if not isinstance(raw, str) or raw in seen:
                continue
            body = json.loads(raw)
            command = body.get("command")
            if body.get("type") == "exec" and isinstance(command, str) and command.startswith(prefix):
                seen.add(raw)
                found.append({key: value for key, value in body.items() if isinstance(key, str)})
        if len(found) >= count:
            return found
        await asyncio.sleep(0)
    raise AssertionError(f"deadlocked, saw {len(found)} of {count}")


def test_startup_refuses_an_unloaded_harness() -> None:
    _startup_refuses(None)
    _startup_refuses("no_such_harness")


def _startup_refuses(name: str | None) -> None:
    port = _free_port()
    previous = {key: os.environ.get(key) for key in ("PORT", "PLE_HARNESS")}
    os.environ["PORT"] = str(port)
    if name is None:
        os.environ.pop("PLE_HARNESS", None)
    else:
        os.environ["PLE_HARNESS"] = name
    box: list[BaseException] = []

    def launch() -> None:
        try:
            main()
        except BaseException as exc:
            box.append(exc)

    thread = threading.Thread(target=launch, daemon=True)
    thread.start()
    thread.join(2)
    try:
        assert not thread.is_alive()
        assert not _port_accepts(port)
        assert box
        exit_error = box[0]
        assert isinstance(exit_error, SystemExit)
        assert exit_error.code != 0
        assert "PLE_HARNESS" in str(exit_error.code)
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _port_accepts(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def test_cancel_during_drain_stays_within_eight() -> None:
    asyncio.run(_drain_sizes())


async def _drain_sizes() -> None:
    peaks: list[tuple[int, int, int]] = []
    for size in (4_000_000, 8_000_000, 10_000_000):
        peak, saw_write = await _cancel_during_drain(b"x" * size)
        peaks.append((size, peak, saw_write))
        assert saw_write == 1, (size, peak, saw_write)
        assert peak <= MAX_IN_FLIGHT, (size, peak, saw_write)
    assert peaks == [(4_000_000, 8, 1), (8_000_000, 8, 1), (10_000_000, 8, 1)]


async def _cancel_during_drain(payload: bytes) -> tuple[int, int]:
    go_big = asyncio.Event()
    big_box: list[asyncio.Task[bool]] = []
    received: list[dict[str, object]] = []

    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model, clock
        holds = [asyncio.create_task(bridge.exec(f"echo hold {index}", timeout_sec=30)) for index in range(4)]
        await go_big.wait()
        big = asyncio.create_task(bridge.write_file("/app/big.bin", payload, append=False))
        big_box.append(big)
        with contextlib.suppress(asyncio.CancelledError):
            await big
        extras = [
            asyncio.create_task(bridge.exec(f"echo extra {index}", timeout_sec=30)) for index in range(MAX_IN_FLIGHT)
        ]
        await asyncio.wait_for(asyncio.gather(*holds, *extras, return_exceptions=True), 2)
        return Outcome(final_message="stopped")

    server, port = await _serve(_Harness(body))
    socket = await websockets.connect(
        f"ws://127.0.0.1:{port}",
        max_size=None,
        ping_interval=None,
        compression=None,
    )
    try:
        return await _pause_and_cancel_the_write(socket, go_big, big_box, received)
    finally:
        _abort_client(socket)
        await _close(server)


async def _pause_and_cancel_the_write(
    socket: ClientConnection,
    go_big: asyncio.Event,
    big_box: list[asyncio.Task[bool]],
    received: list[dict[str, object]],
) -> tuple[int, int]:
    await socket.send(json.dumps(_task()))
    for _ in range(4):
        received.append(_object(await _recv_text(socket, 2)))
    pause, resume = _pause_resume(socket)
    pause()
    go_big.set()
    for _ in range(200):
        if big_box:
            break
        await asyncio.sleep(0)
    if not big_box:
        raise AssertionError("write never started")
    await asyncio.sleep(0.2)
    if big_box[0].done():
        raise AssertionError("write finished before the buffer blocked")
    big_box[0].cancel()
    for _ in range(5):
        await asyncio.sleep(0)
    resume()
    await _collect_until_closed(socket, received)
    requests = [frame for frame in received if frame.get("type") in {"exec", "write_file", "read_file", "http"}]
    saw_write = sum(1 for frame in requests if frame.get("type") == "write_file")
    return len(requests), saw_write


async def _recv_text(socket: ClientConnection, limit: float) -> str:
    raw = await asyncio.wait_for(socket.recv(), limit)
    if not isinstance(raw, str):
        raise AssertionError("binary frame")
    return raw


def _pause_resume(socket: ClientConnection) -> tuple[Callable[[], None], Callable[[], None]]:
    transport = getattr(socket, "transport", None)
    pause = getattr(transport, "pause_reading", None)
    resume = getattr(transport, "resume_reading", None)
    if not callable(pause) or not callable(resume):
        raise AssertionError("client transport cannot pause")
    return pause, resume


async def _collect_until_closed(socket: ClientConnection, received: list[dict[str, object]]) -> None:
    while True:
        try:
            raw = await _recv_text(socket, 0.5)
        except TimeoutError:
            return
        except ConnectionClosed as exc:
            code = exc.rcvd.code if exc.rcvd is not None else None
            if code in {1002, 1007, 1011}:
                raise AssertionError(f"socket closed {code}") from exc
            return
        received.append(_object(raw))


def _abort_client(socket: ClientConnection) -> None:
    transport = getattr(socket, "transport", None)
    abort = getattr(transport, "abort", None)
    if abort is not None:
        with contextlib.suppress(Exception):
            abort()


def test_cancelled_write_keeps_the_session_and_other_holds() -> None:
    asyncio.run(_cancelled_write_keeps_the_session())


async def _cancelled_write_keeps_the_session() -> None:
    payload = b"y" * 8_000_000
    go = asyncio.Event()
    big_box: list[asyncio.Task[bool]] = []

    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model, clock
        holds = [asyncio.create_task(bridge.exec(f"echo hold {index}", timeout_sec=30)) for index in range(2)]
        await go.wait()
        big = asyncio.create_task(bridge.write_file("/app/big.bin", payload, append=False))
        big_box.append(big)
        with contextlib.suppress(asyncio.CancelledError):
            await big
        finished = await asyncio.wait_for(asyncio.gather(*holds), 3)
        alive = all(item.exit_code == 0 for item in finished)
        return Outcome(final_message="alive" if alive else "holds failed")

    server, port = await _serve(_Harness(body))
    socket = await websockets.connect(
        f"ws://127.0.0.1:{port}",
        max_size=None,
        ping_interval=None,
        compression=None,
    )
    try:
        await socket.send(json.dumps(_task()))
        hold_ids: list[str] = []
        for _ in range(2):
            frame = _object(await _recv_text(socket, 2))
            assert frame.get("type") == "exec"
            hold_ids.append(_text(frame.get("id")))
        pause, resume = _pause_resume(socket)
        pause()
        go.set()
        for _ in range(200):
            if big_box:
                break
            await asyncio.sleep(0)
        if not big_box:
            raise AssertionError("write never started")
        await asyncio.sleep(0.2)
        if big_box[0].done():
            raise AssertionError("write finished before the buffer blocked")
        big_box[0].cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        resume()
        terminal, saw_write, malformed = await _answer_holds_until_done(socket, hold_ids)
        assert malformed == 0
        assert saw_write == 1
        assert terminal.get("type") == "done"
        assert terminal.get("final_message") == "alive"
    finally:
        _abort_client(socket)
        await _close(server)


async def _answer_holds_until_done(socket: ClientConnection, hold_ids: list[str]) -> tuple[dict[str, object], int, int]:
    replied = False
    saw_write = 0
    malformed = 0
    while True:
        try:
            raw = await _recv_text(socket, 3)
        except TimeoutError:
            raise AssertionError("session ended without done") from None
        except ConnectionClosed as exc:
            raise AssertionError(f"socket closed before done: {exc}") from exc
        if not replied:
            for ident in hold_ids:
                await socket.send(
                    json.dumps(_result(ident, exit_code=0, output="ok", truncated=False, timed_out=False))
                )
            replied = True
        try:
            frame = _object(raw)
        except (json.JSONDecodeError, AssertionError):
            malformed += 1
            continue
        if frame.get("type") == "write_file":
            saw_write += 1
        if frame.get("type") in {"done", "error"}:
            return frame, saw_write, malformed


def test_cancelled_turn_keeps_the_summary_and_the_usage() -> None:
    asyncio.run(_cancelled_turn_keeps_the_summary())


async def _cancelled_turn_keeps_the_summary() -> None:
    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model, clock
        try:
            await asyncio.sleep(3600)
        finally:
            await bridge.log("saved summary")
            await bridge.usage("claude-opus-5-5", 11, 22)
        return Outcome(final_message="should not win")

    async def reply(frame: dict[str, object]) -> dict[str, object] | None:
        del frame
        return None

    server, port = await _serve(_Harness(body))
    try:
        async with Evaluator(port, reply) as evaluator:
            await evaluator.send(_task())
            await asyncio.sleep(0.05)
            started = time.monotonic()
            await evaluator.send({"type": "cancel", "reason": "timeout"})
            terminal = await evaluator.finished(12)
        elapsed = time.monotonic() - started
        assert terminal.get("type") == "done", terminal
        assert terminal.get("final_message") == "saved summary", terminal
        assert [frame.get("text") for frame in evaluator.of_type("log")] == ["saved summary"]
        usage = evaluator.of_type("usage")
        assert [frame.get("input_tokens") for frame in usage] == [11]
        assert [frame.get("output_tokens") for frame in usage] == [22]
        assert elapsed < EVALUATOR_CANCEL_WINDOW_SEC, elapsed
    finally:
        await _close(server)


def test_cancelled_multibyte_frame_stays_well_formed() -> None:
    asyncio.run(_cancelled_multibyte_frame())


async def _cancelled_multibyte_frame() -> None:
    command = "é" * 4_000_000
    frames = await _cancel_blocked_exec(command)
    commands = frames["commands"]
    assert isinstance(commands, list)
    assert frames["close"] not in {1002, 1007, 1011}
    assert frames["malformed"] == 0
    assert command in commands
    assert frames["done"] == "alive"


def test_cancel_does_not_corrupt_a_pong() -> None:
    asyncio.run(_cancel_does_not_corrupt_a_pong())


async def _cancel_does_not_corrupt_a_pong() -> None:
    frames = await _cancel_blocked_exec("echo " + ("Z" * 8_000_000), ping=True)
    assert frames["pong"] is True
    assert frames["close"] not in {1002, 1007, 1011}
    assert frames["malformed"] == 0
    assert frames["done"] == "alive"


def test_cancelled_drain_frames_are_json() -> None:
    asyncio.run(_cancelled_drain_frames_are_json())


async def _cancelled_drain_frames_are_json() -> None:
    peak, saw_write = await _cancel_during_drain(b"x" * 4_000_000)
    assert saw_write == 1
    assert peak <= MAX_IN_FLIGHT


def test_delivered_frame_keeps_its_slot_when_the_buffer_is_empty() -> None:
    asyncio.run(_delivered_frame_keeps_its_slot())


async def _delivered_frame_keeps_its_slot() -> None:
    class _Transport:
        def get_write_buffer_size(self) -> int:
            return 0

    class _Gate:
        def __init__(self) -> None:
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self.frames: list[str] = []
            self.transport = _Transport()

        async def send(self, message: str) -> None:
            self.frames.append(message)
            self.entered.set()
            await self.release.wait()

    class _Clock:
        def cancel(self) -> None:
            return

    gate = _Gate()
    bridge = ProtocolBridge(gate, _Clock(), Limits())
    writer = asyncio.create_task(bridge.write_file("/app/a.bin", b"hi"))
    await asyncio.wait_for(gate.entered.wait(), 1)
    writer.cancel()
    for _ in range(5):
        await asyncio.sleep(0)
    follow = [asyncio.create_task(bridge.exec(f"echo extra {index}", timeout_sec=30)) for index in range(MAX_IN_FLIGHT)]
    gate.release.set()
    await asyncio.gather(writer, return_exceptions=True)
    for _ in range(50):
        extras = [
            json.loads(raw).get("command")
            for raw in gate.frames
            if json.loads(raw).get("command", "").startswith("echo extra")
        ]
        if len(extras) >= MAX_IN_FLIGHT - 1:
            break
        await asyncio.sleep(0)
    kinds = [json.loads(raw).get("type") for raw in gate.frames]
    assert kinds.count("write_file") == 1
    assert len(extras) == MAX_IN_FLIGHT - 1, (len(gate.frames), extras)
    assert len(gate.frames) == MAX_IN_FLIGHT, len(gate.frames)
    for call in follow:
        call.cancel()
    await asyncio.gather(*follow, return_exceptions=True)


def test_requests_continue_after_taskgroup_recovery() -> None:
    asyncio.run(_requests_continue_after_taskgroup())


async def _requests_continue_after_taskgroup() -> None:
    class _Gate:
        def __init__(self) -> None:
            self.frames: list[str] = []

        async def send(self, message: str) -> None:
            self.frames.append(message)

    class _Clock:
        def cancel(self) -> None:
            return

    gate = _Gate()
    bridge = ProtocolBridge(gate, _Clock(), Limits())

    async def work() -> str:
        parent = asyncio.current_task()
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.TaskGroup() as group:

                async def boom() -> None:
                    assert parent is not None
                    loop.call_soon(parent.cancel)
                    raise RuntimeError("boom")

                group.create_task(boom())
                await asyncio.sleep(1)
        except ExceptionGroup:
            pass
        task = asyncio.current_task()
        assert task is not None
        assert task.cancelling() == 1
        assert getattr(task, "_must_cancel", False) is False
        await bridge.exec("echo after-exec", timeout_sec=30)
        await bridge.read_file("/app/a")
        await bridge.write_file("/app/b", b"z")
        await bridge.http("GET", "http://example.test/tool")
        return "ran"

    job = asyncio.create_task(work())
    seen: set[str] = set()
    for _ in range(50):
        for raw in gate.frames:
            if raw in seen:
                continue
            seen.add(raw)
            body = json.loads(raw)
            kind = body.get("type")
            ident = body.get("id")
            if kind == "exec":
                bridge.feed(json.dumps(_result(ident, exit_code=0, output="ok", truncated=False, timed_out=False)))
            elif kind == "read_file":
                bridge.feed(json.dumps(_result(ident, ok=True, content_b64=base64.standard_b64encode(b"a").decode())))
            elif kind == "write_file":
                bridge.feed(json.dumps(_result(ident, ok=True)))
            elif kind == "http":
                bridge.feed(json.dumps(_result(ident, ok=True, status=200, headers={}, body_b64="")))
        if job.done():
            break
        await asyncio.sleep(0)
    assert await asyncio.wait_for(job, 1) == "ran"
    kinds = [json.loads(raw).get("type") for raw in gate.frames]
    assert kinds == ["exec", "read_file", "write_file", "http"]


def test_cancelled_subtask_still_sends_log_and_usage() -> None:
    asyncio.run(_cancelled_subtask_sends_log_and_usage())


async def _cancelled_subtask_sends_log_and_usage() -> None:
    class _Gate:
        def __init__(self) -> None:
            self.frames: list[str] = []

        async def send(self, message: str) -> None:
            self.frames.append(message)

    class _Clock:
        def cancel(self) -> None:
            return

    gate = _Gate()
    bridge = ProtocolBridge(gate, _Clock(), Limits())

    async def child() -> None:
        try:
            await asyncio.sleep(30)
        finally:
            await bridge.log("child log")
            await bridge.usage("claude-opus-5-5", 5, 6)

    job = asyncio.create_task(child())
    await asyncio.sleep(0)
    job.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await job
    assert job.cancelled()
    bodies = [json.loads(raw) for raw in gate.frames]
    assert [body.get("text") for body in bodies if body.get("type") == "log"] == ["child log"]
    usage = [body for body in bodies if body.get("type") == "usage"]
    assert [body.get("input_tokens") for body in usage] == [5]
    assert [body.get("output_tokens") for body in usage] == [6]


def test_cleanup_does_not_swallow_a_second_cancel() -> None:
    asyncio.run(_cleanup_does_not_swallow_a_second_cancel())


async def _cleanup_does_not_swallow_a_second_cancel() -> None:
    class _Gate:
        def __init__(self) -> None:
            self.frames: list[str] = []

        async def send(self, message: str) -> None:
            self.frames.append(message)

    class _Clock:
        def cancel(self) -> None:
            return

    gate = _Gate()
    bridge = ProtocolBridge(gate, _Clock(), Limits())

    async def work() -> str:
        try:
            await asyncio.sleep(30)
        finally:
            await bridge.log("kept")
            await bridge.usage("claude-opus-5-5", 3, 4)
        return "swallowed"

    job = asyncio.create_task(work())
    await asyncio.sleep(0)
    job.cancel()
    job.cancel()
    try:
        await job
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("the second cancel was swallowed")
    bodies = [json.loads(raw) for raw in gate.frames]
    assert [body.get("text") for body in bodies if body.get("type") == "log"] == ["kept"]
    usage = [body for body in bodies if body.get("type") == "usage"]
    assert [body.get("input_tokens") for body in usage] == [3]


def test_timeout_during_log_cancels() -> None:
    asyncio.run(_timeout_during_log())


async def _timeout_during_log() -> None:
    gate = _BlockingGate()
    bridge = ProtocolBridge(gate, _NoClock(), Limits())

    async def work() -> str:
        try:
            async with asyncio.timeout(0.05):
                await bridge.log("hello-timeout")
            return "normal"
        except TimeoutError:
            return "timeout"

    job = asyncio.create_task(work())
    await asyncio.wait_for(gate.entered.wait(), 1)
    await asyncio.sleep(0.1)
    gate.release.set()
    assert await job == "timeout"
    assert [json.loads(raw).get("text") for raw in gate.frames] == ["hello-timeout"]


def test_second_cancel_during_log_is_not_dropped() -> None:
    asyncio.run(_second_cancel_during_log())


async def _second_cancel_during_log() -> None:
    gate = _BlockingGate()
    bridge = ProtocolBridge(gate, _NoClock(), Limits())

    async def work() -> str:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await bridge.log("second")
            return "dropped"
        raise AssertionError("sleep finished")

    job = asyncio.create_task(work())
    await asyncio.sleep(0)
    job.cancel()
    await asyncio.wait_for(gate.entered.wait(), 1)
    job.cancel()
    await asyncio.sleep(0)
    gate.release.set()
    try:
        await job
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("the second cancel was dropped")
    assert [json.loads(raw).get("text") for raw in gate.frames] == ["second"]


def test_cancel_during_send_outcome_propagates() -> None:
    asyncio.run(_cancel_during_send_outcome())


async def _cancel_during_send_outcome() -> None:
    gate = _BlockingGate()
    bridge = ProtocolBridge(gate, _NoClock(), Limits())

    async def work() -> str:
        await bridge.send_outcome("intended", None)
        return "normal"

    job = asyncio.create_task(work())
    await asyncio.wait_for(gate.entered.wait(), 1)
    job.cancel()
    await asyncio.sleep(0)
    gate.release.set()
    try:
        await job
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("send_outcome swallowed the cancel")
    bodies = [json.loads(raw) for raw in gate.frames]
    assert [body.get("final_message") for body in bodies] == ["intended"]


def test_stop_during_log_sends_usage_and_the_final_message() -> None:
    asyncio.run(_stop_during_log())


async def _stop_during_log() -> None:
    gate = _BlockingGate()
    bridge = ProtocolBridge(gate, _NoClock(), Limits())
    saw_finally: list[str] = []

    async def body() -> Outcome:
        try:
            await bridge.log("L" * 200_000)
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            pass
        finally:
            saw_finally.append("finally")
            await bridge.usage("claude-opus-5-5", 7, 8)
        return Outcome(final_message="intended")

    runner = asyncio.create_task(body())
    await asyncio.wait_for(gate.entered.wait(), 1)

    async def release_soon() -> None:
        await asyncio.sleep(0.05)
        gate.release.set()

    releaser = asyncio.create_task(release_soon())
    started = time.monotonic()
    outcome = await _stop(runner, bridge)
    await releaser
    elapsed = time.monotonic() - started
    bodies = [json.loads(raw) for raw in gate.frames]
    assert outcome.final_message == "intended", outcome.final_message[:24]
    assert saw_finally == ["finally"]
    assert [body.get("input_tokens") for body in bodies if body.get("type") == "usage"] == [7]
    assert elapsed < 0.4, elapsed


def test_cancel_during_a_large_log_does_not_stall() -> None:
    asyncio.run(_cancel_during_a_large_log())


async def _cancel_during_a_large_log() -> None:
    text = "L" * 8_000_000
    runner_box: list[asyncio.Task[Outcome]] = []

    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model, clock
        current = asyncio.current_task()
        if current is None:
            raise AssertionError("no runner")
        runner_box.append(current)
        try:
            await bridge.log(text)
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            pass
        finally:
            await bridge.usage("claude-opus-5-5", 7, 8)
        return Outcome(final_message="intended")

    server, port = await _serve(_Harness(body))
    socket = await websockets.connect(
        f"ws://127.0.0.1:{port}",
        max_size=None,
        ping_interval=None,
        compression=None,
    )
    try:
        await socket.send(json.dumps(_task()))
        pause, resume = _pause_resume(socket)
        pause()
        for _ in range(200):
            if runner_box:
                break
            await asyncio.sleep(0)
        if not runner_box:
            raise AssertionError("runner never started")
        await asyncio.sleep(0.2)
        if runner_box[0].done():
            raise AssertionError("log finished before the cancel")
        started = time.monotonic()
        await socket.send(json.dumps({"type": "cancel", "reason": "timeout"}))
        runner_box[0].cancel()
        await asyncio.sleep(0)
        resume()
        frames = await _read_until_terminal(socket)
        elapsed = time.monotonic() - started
        assert [frame.get("type") for frame in frames] == ["log", "usage", "done"]
        assert frames[0].get("text") == text
        assert frames[1].get("input_tokens") == 7
        assert frames[2].get("final_message") == "intended"
        assert elapsed < 2, elapsed
    finally:
        _abort_client(socket)
        await _close(server)


async def _read_until_terminal(socket: ClientConnection) -> list[dict[str, object]]:
    frames: list[dict[str, object]] = []
    while True:
        frames.append(_object(await _recv_text(socket, 12)))
        if frames[-1].get("type") in {"done", "error"}:
            return frames


class _BlockingGate:
    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.frames: list[str] = []

    async def send(self, message: str) -> None:
        self.frames.append(message)
        self.entered.set()
        await self.release.wait()


class _NoClock:
    def cancel(self) -> None:
        return


async def _cancel_blocked_exec(command: str, *, ping: bool = False) -> dict[str, object]:
    go = asyncio.Event()
    big_box: list[asyncio.Task[object]] = []

    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model, clock
        holds = [asyncio.create_task(bridge.exec(f"echo hold {index}", timeout_sec=30)) for index in range(2)]
        await go.wait()
        big = asyncio.create_task(bridge.exec(command, timeout_sec=30))
        big_box.append(big)
        with contextlib.suppress(asyncio.CancelledError):
            await big
        finished = await asyncio.wait_for(asyncio.gather(*holds), 3)
        alive = all(item.exit_code == 0 for item in finished)
        return Outcome(final_message="alive" if alive else "holds failed")

    server, port = await _serve(_Harness(body))
    socket = await websockets.connect(
        f"ws://127.0.0.1:{port}",
        max_size=None,
        ping_interval=None,
        compression=None,
    )
    malformed = 0
    commands: list[str] = []
    done = ""
    close: int | None = None
    pong = False
    try:
        await socket.send(json.dumps(_task()))
        hold_ids: list[str] = []
        for _ in range(2):
            frame = _object(await _recv_text(socket, 2))
            hold_ids.append(_text(frame.get("id")))
        pause, resume = _pause_resume(socket)
        pause()
        go.set()
        for _ in range(200):
            if big_box:
                break
            await asyncio.sleep(0)
        if not big_box:
            raise AssertionError("exec never started")
        await asyncio.sleep(0.2)
        if big_box[0].done():
            raise AssertionError("exec finished before the buffer blocked")
        pong_received = await socket.ping() if ping else None
        big_box[0].cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        resume()
        if pong_received is not None:
            pong, close = await _await_pong(pong_received)
        done, malformed, commands, close = await _read_exec_until_done(socket, hold_ids, close)
    finally:
        _abort_client(socket)
        await _close(server)
    return {"close": close, "malformed": malformed, "commands": commands, "done": done, "pong": pong}


async def _await_pong(waiter: Awaitable[object]) -> tuple[bool, int | None]:
    try:
        await asyncio.wait_for(waiter, 3)
    except ConnectionClosed as exc:
        code = exc.rcvd.code if exc.rcvd is not None else None
        raise AssertionError(f"pong failed, close {code}") from exc
    return True, None


async def _read_exec_until_done(
    socket: ClientConnection, hold_ids: list[str], close: int | None
) -> tuple[str, int, list[str], int | None]:
    malformed = 0
    commands: list[str] = []
    while True:
        try:
            raw = await _recv_text(socket, 3)
        except TimeoutError:
            raise AssertionError("session ended without done") from None
        except ConnectionClosed as exc:
            code = exc.rcvd.code if exc.rcvd is not None else None
            raise AssertionError(f"socket closed before done: {code}") from exc
        for ident in hold_ids:
            await socket.send(json.dumps(_result(ident, exit_code=0, output="ok", truncated=False, timed_out=False)))
        hold_ids.clear()
        try:
            frame = _object(raw)
        except (json.JSONDecodeError, AssertionError):
            malformed += 1
            continue
        if frame.get("type") == "exec" and isinstance(frame.get("command"), str):
            commands.append(_text(frame.get("command")))
        if frame.get("type") == "done":
            return _text(frame.get("final_message")), malformed, commands, close


def test_clean_close_unblocks_the_session() -> None:
    asyncio.run(_clean_close())


async def _clean_close() -> None:
    finished = asyncio.Event()
    saw = asyncio.Event()

    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model, clock
        result = await bridge.exec("sleep 30", timeout_sec=30)
        finished.set()
        return Outcome(final_message=result.output)

    async def reply(frame: dict[str, object]) -> dict[str, object] | None:
        saw.set()
        await asyncio.Event().wait()
        return None

    server, port = await _serve(_Harness(body))
    try:
        async with Evaluator(port, reply) as evaluator:
            await evaluator.send(_task())
            await asyncio.wait_for(saw.wait(), 5)
            await evaluator.close(1000)
            await asyncio.wait_for(finished.wait(), 2)
        for _ in range(50):
            if not getattr(server, "connections", None):
                break
            await asyncio.sleep(0)
        else:
            raise AssertionError("session still running after a clean close")
    finally:
        await asyncio.wait_for(_close(server), 3)


def test_cancelled_call_keeps_its_slot_until_the_evaluator_answers() -> None:
    asyncio.run(_slot_held())


async def _slot_held() -> None:
    current = 0
    high = 0
    eight = asyncio.Event()
    release = asyncio.Event()
    extra_sent = asyncio.Event()
    lock = asyncio.Lock()

    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model, clock
        calls = [asyncio.create_task(bridge.exec(f"echo {index}", timeout_sec=30)) for index in range(MAX_IN_FLIGHT)]
        await asyncio.wait_for(eight.wait(), 5)
        for call in calls:
            call.cancel()
        await asyncio.gather(*calls, return_exceptions=True)
        extra = asyncio.create_task(bridge.exec("echo extra", timeout_sec=30))
        await asyncio.sleep(0.3)
        leaked = extra_sent.is_set()
        release.set()
        await extra
        return Outcome(final_message="leaked" if leaked else "held")

    async def reply(frame: dict[str, object]) -> dict[str, object]:
        nonlocal current, high
        async with lock:
            current += 1
            high = max(high, current)
            if current >= MAX_IN_FLIGHT:
                eight.set()
            if frame.get("command") == "echo extra":
                extra_sent.set()
        await release.wait()
        async with lock:
            current -= 1
        return await _ok_exec(frame)

    server, port = await _serve(_Harness(body))
    try:
        async with Evaluator(port, reply) as evaluator:
            await evaluator.send(_task())
            terminal = await evaluator.finished(5)
        assert terminal.get("final_message") == "held"
        assert high == MAX_IN_FLIGHT
        assert len(evaluator.of_type("exec")) == MAX_IN_FLIGHT + 1
    finally:
        await _close(server)


def test_mcp_headers_and_sse_body_round_trip() -> None:
    asyncio.run(_mcp())


async def _mcp() -> None:
    sse = 'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{}}\n\n'

    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model, clock
        result = await bridge.http(
            "POST",
            "http://127.0.0.1:8000/mcp/",
            headers={
                "Accept": "application/json, text/event-stream",
                "Mcp-Session-Id": "sess-1",
                "MCP-Protocol-Version": "2025-06-18",
            },
            body=b'{"jsonrpc":"2.0","method":"tools/list"}',
            timeout_sec=30,
        )
        return Outcome(final_message=_mcp_summary(result))

    async def reply(frame: dict[str, object]) -> dict[str, object]:
        headers = frame.get("headers")
        assert isinstance(headers, dict)
        assert headers.get("Accept") == "application/json, text/event-stream"
        assert headers.get("Mcp-Session-Id") == "sess-1"
        assert headers.get("MCP-Protocol-Version") == "2025-06-18"
        body = base64.standard_b64decode(_text(frame.get("body_b64")))
        assert body == b'{"jsonrpc":"2.0","method":"tools/list"}'
        return _result(
            frame.get("id"),
            ok=True,
            status=200,
            headers={
                "Mcp-Session-Id": "sess-1",
                "MCP-Protocol-Version": "2025-06-18",
                "Content-Type": "text/event-stream",
            },
            body_b64=base64.standard_b64encode(sse.encode()).decode("ascii"),
            truncated=False,
        )

    server, port = await _serve(_Harness(body))
    try:
        async with Evaluator(port, reply) as evaluator:
            task = _task()
            task["mcp_servers"] = [
                {"name": "apps", "url": "http://127.0.0.1:8000/mcp/", "transport": "streamable-http"}
            ]
            await evaluator.send(task)
            terminal = await evaluator.finished(5)
        assert terminal.get("final_message") == f"200:{sse}"
    finally:
        await _close(server)


def _mcp_summary(result: HttpResult) -> str:
    session = result.headers.get("Mcp-Session-Id")
    version = result.headers.get("MCP-Protocol-Version")
    if session != "sess-1" or version != "2025-06-18":
        return "headers lost"
    return f"{result.status}:{result.body.decode()}"


def test_malformed_requests_are_not_sent() -> None:
    asyncio.run(_malformed_out())


async def _malformed_out() -> None:
    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model, clock
        refused: list[str] = []
        for label, call in (
            ("command", bridge.exec("")),
            ("nul", bridge.exec("echo\x00hi")),
            ("path", bridge.read_file("")),
            ("url", bridge.http("GET", "http://127.0.0.1:8000/../secret")),
        ):
            try:
                await call
            except ProtocolError:
                refused.append(label)
        await bridge.usage("claude-opus-5-5", -1, 1, 0)
        await bridge.usage("claude-opus-5-5", 3, 4, 0)
        return Outcome(final_message=",".join(refused))

    server, port = await _serve(_Harness(body))
    try:
        async with Evaluator(port, _ok_exec) as evaluator:
            await evaluator.send(_task())
            terminal = await evaluator.finished(5)
        assert terminal.get("final_message") == "command,nul,path,url"
        assert evaluator.of_type("exec") == []
        assert evaluator.of_type("read_file") == []
        assert evaluator.of_type("http") == []
        usage = evaluator.of_type("usage")
        assert len(usage) == 1
        assert usage[0].get("input_tokens") == 3
    finally:
        await _close(server)


def test_a_malformed_result_does_not_end_the_session() -> None:
    asyncio.run(_malformed_in())


async def _malformed_in() -> None:
    async def body(task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model, clock
        result = await bridge.exec("echo hi", timeout_sec=5)
        return Outcome(final_message=result.output)

    async def reply(frame: dict[str, object]) -> dict[str, object] | None:
        socket_send = reply_send.get("send")
        if socket_send is None:
            return None
        await socket_send("not-json")
        await socket_send(json.dumps({"type": "nope"}))
        return await _ok_exec(frame)

    reply_send: dict[str, Callable[[str], Awaitable[None]]] = {}

    server, port = await _serve(_Harness(body))
    try:
        async with Evaluator(port, reply) as evaluator:
            reply_send["send"] = evaluator.send
            await evaluator.send(_task())
            terminal = await evaluator.finished(5)
        assert terminal.get("final_message") == "ok"
    finally:
        await _close(server)


def test_model_stream_delivers_the_first_token_before_the_response_ends() -> None:
    asyncio.run(_stream())


async def _stream() -> None:
    first = asyncio.Event()
    loop = asyncio.get_running_loop()
    seen: list[bytes] = []

    def on_delta(text: str) -> None:
        if text:
            loop.call_soon_threadsafe(first.set)

    async def client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        header = await reader.readuntil(b"\r\n\r\n")
        length = _content_length(header)
        seen.append(await reader.readexactly(length))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n")
        await _chunk(writer, b'data: {"choices":[{"index":0,"delta":{"content":"hel"}}]}\n\n')
        await writer.drain()
        await asyncio.wait_for(first.wait(), 3)
        tool = (
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1",'
            b'"function":{"name":"exec","arguments":"{\\"command\\":\\"ls\\"}"}}]}}]}\n\n'
        )
        await _chunk(writer, tool)
        await _chunk(
            writer,
            b'data: {"choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":"stop"}],'
            b'"usage":{"prompt_tokens":5,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":1}}}\n\n',
        )
        await _chunk(writer, b"data: [DONE]\n\n")
        await _chunk(writer, b"")
        writer.close()

    server = await asyncio.start_server(client, "127.0.0.1", 0)
    sockets = server.sockets
    if not sockets:
        raise AssertionError("model server has no socket")
    port = sockets[0].getsockname()[1]
    model = StreamingModel(f"http://127.0.0.1:{port}/v1", "test-key", "claude-opus-5-5", timeout=5, on_delta=on_delta)
    try:
        reply = await model.complete(
            [{"role": "user", "content": "hi"}], tools=[{"type": "function", "function": {"name": "exec"}}]
        )
    finally:
        server.close()
        await server.wait_closed()
    request = json.loads(seen[0])
    assert request["stream"] is True
    assert request["model"] == "claude-opus-5-5"
    assert reply.content == "hello"
    assert reply.input_tokens == 5
    assert reply.output_tokens == 2
    assert reply.cache_read_tokens == 1
    assert len(reply.tool_calls) == 1
    assert reply.tool_calls[0].name == "exec"
    assert reply.tool_calls[0].arguments == '{"command":"ls"}'


def test_model_stream_error_event_fails_the_call() -> None:
    asyncio.run(_stream_error())


async def _stream_error() -> None:
    chunks = [
        b'data: {"choices":[{"index":0,"delta":{"content":"hel"}}]}\n\n',
        b'event: error\ndata: {"error":{"message":"overloaded"}}\n\n',
        b'data: {"choices":[{"index":0,"delta":{"content":"lo"}}]}\n\n',
        b"data: [DONE]\n\n",
    ]
    request, outcome = await _drive_model(chunks)
    assert request["stream"] is True
    assert isinstance(outcome, RuntimeError)
    assert "overloaded" in str(outcome)


def test_model_stream_keeps_the_tool_call_id() -> None:
    asyncio.run(_tool_id())


async def _tool_id() -> None:
    chunks = [
        (
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1",'
            b'"function":{"name":"exec","arguments":"{"}}]}}]}\n\n'
        ),
        (
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"",'
            b'"function":{"arguments":"\\"command\\":\\"ls\\"}"}}]}}]}\n\n'
        ),
        b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n',
        b"data: [DONE]\n\n",
    ]
    _request, outcome = await _drive_model(chunks)
    assert isinstance(outcome, ModelReply)
    assert len(outcome.tool_calls) == 1
    assert outcome.tool_calls[0].id == "call_1"
    assert outcome.tool_calls[0].name == "exec"
    assert outcome.tool_calls[0].arguments == '{"command":"ls"}'


def test_model_stream_asks_for_usage() -> None:
    asyncio.run(_usage_flag())


async def _usage_flag() -> None:
    chunks = [
        b'data: {"choices":[{"index":0,"delta":{"content":"ok"}}]}\n\n',
        b'data: {"choices":[],"usage":{"prompt_tokens":4,"completion_tokens":1}}\n\n',
        b"data: [DONE]\n\n",
    ]
    request, outcome = await _drive_model(chunks)
    options = request.get("stream_options")
    assert isinstance(options, dict)
    assert options.get("include_usage") is True
    assert isinstance(outcome, ModelReply)
    assert outcome.input_tokens == 4
    assert outcome.output_tokens == 1


async def _drive_model(chunks: list[bytes]) -> tuple[dict[str, object], ModelReply | Exception]:
    seen: list[bytes] = []

    async def client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        header = await reader.readuntil(b"\r\n\r\n")
        length = _content_length(header)
        seen.append(await reader.readexactly(length))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n")
        try:
            for chunk in chunks:
                await _chunk(writer, chunk)
            await _chunk(writer, b"")
            writer.close()
        except (BrokenPipeError, ConnectionError, ConnectionResetError):
            writer.close()

    server = await asyncio.start_server(client, "127.0.0.1", 0)
    sockets = server.sockets
    if not sockets:
        raise AssertionError("model server has no socket")
    port = sockets[0].getsockname()[1]
    model = StreamingModel(f"http://127.0.0.1:{port}/v1", "test-key", "claude-opus-5-5", timeout=5)
    try:
        try:
            outcome: ModelReply | Exception = await model.complete([{"role": "user", "content": "hi"}])
        except Exception as exc:
            outcome = exc
    finally:
        server.close()
        await server.wait_closed()
    if not seen:
        raise AssertionError("model request was not sent")
    loaded: object = cast(object, json.loads(seen[0]))
    if not isinstance(loaded, dict):
        raise AssertionError("model request is not an object")
    request = {key: value for key, value in loaded.items() if isinstance(key, str)}
    return request, outcome


def _content_length(header: bytes) -> int:
    for line in header.split(b"\r\n"):
        if line.lower().startswith(b"content-length:"):
            return int(line.split(b":", 1)[1].strip())
    raise AssertionError("no content length")


async def _chunk(writer: asyncio.StreamWriter, data: bytes) -> None:
    writer.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
    await writer.drain()


_REQUIRED = (
    "pulp",
    "shapely",
    "pypdf",
    "pdfplumber",
    "pymupdf",
    "openpyxl",
    "python-docx",
    "pandas",
    "scipy",
    "ortools",
    "pillow",
    "ifcopenshell",
)
_TWO_GIB = 2 * 1024**3


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def test_submission_serve_sets_ple_harness() -> None:
    text = (Path(__file__).resolve().parents[1] / "submission.yaml").read_text(encoding="utf-8")
    serve = ""
    for line in text.splitlines():
        if line.startswith("serve:"):
            serve = line.split(":", 1)[1].strip()
    assert serve.startswith("PLE_HARNESS=")
    name = serve.removeprefix("PLE_HARNESS=").split(None, 1)[0]
    assert name == "grok_hybrid"
    assert re.fullmatch(r"[a-z][a-z0-9_]*", name)
    assert serve.endswith("python -m ple_arena.serve")


def test_wheelhouse_fits_glibc_2_31() -> None:
    module = _build_wheels()
    path = Path(__file__).resolve().parents[1] / "kit_entry" / "pins.json"
    loaded: object = cast(object, json.loads(path.read_text(encoding="utf-8")))
    assert isinstance(loaded, dict)
    assert loaded.get("glibc_max") == "2.31"
    pins = {key: value for key, value in loaded.items() if isinstance(key, str)}
    assert module.audit_pins(pins) is None
    wheels = pins.get("wheels")
    assert isinstance(wheels, list)
    names = [item.get("filename") for item in wheels if isinstance(item, dict) and item.get("dist") == "cryptography"]
    assert names == ["cryptography-50.0.2-cp311-abi3-manylinux2014_x86_64.manylinux_2_17_x86_64.whl"]
    reason = module.unfit_wheel("cryptography-50.0.2-cp311-abi3-manylinux_2_34_x86_64.whl", (2, 31))
    assert isinstance(reason, str)
    assert "2.34" in reason
    assert module.unfit_wheel(names[0], (2, 31)) is None


def _build_wheels() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "kit_entry" / "build_wheels.py"
    spec = importlib.util.spec_from_file_location("kit_build_wheels", path)
    if spec is None or spec.loader is None:
        raise AssertionError("build_wheels.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_solver_pins_cover_both_abis_under_two_gib() -> None:
    path = Path(__file__).resolve().parents[1] / "kit_entry" / "pins.json"
    loaded: object = cast(object, json.loads(path.read_text(encoding="utf-8")))
    assert isinstance(loaded, dict)
    assert loaded.get("platform_machine") == "x86_64"
    wheels = loaded.get("wheels")
    assert isinstance(wheels, list)
    total = 0
    covered: dict[str, set[str]] = {}
    known: set[str] = set()
    parsed: list[tuple[str, list[str], list[str]]] = []
    for item in wheels:
        assert isinstance(item, dict)
        dist = item.get("dist")
        digest = item.get("sha256")
        size = item.get("size")
        pythons = item.get("python")
        filename = item.get("filename")
        requires = item.get("requires")
        url = item.get("url")
        assert isinstance(dist, str)
        assert dist
        assert isinstance(digest, str)
        assert len(digest) == 64
        assert all(char in "0123456789abcdef" for char in digest)
        assert isinstance(size, int)
        assert not isinstance(size, bool)
        assert size > 0
        assert isinstance(filename, str)
        assert filename.endswith(".whl")
        assert "/" not in filename
        assert isinstance(url, str)
        assert url.startswith("https://files.pythonhosted.org/")
        assert isinstance(pythons, list)
        assert isinstance(requires, list)
        tags = [tag for tag in pythons if isinstance(tag, str)]
        deps = [dep for dep in requires if isinstance(dep, str)]
        assert len(tags) == len(pythons)
        assert len(deps) == len(requires)
        key = _norm(dist)
        known.add(key)
        covered.setdefault(key, set()).update(tags)
        parsed.append((key, tags, deps))
        total += size
    assert total < _TWO_GIB
    for name in _REQUIRED:
        assert {"cp311", "cp312"} <= covered.get(_norm(name), set())
    for _key, tags, deps in parsed:
        for dep in deps:
            assert _norm(dep) in known
            assert set(tags) <= covered[_norm(dep)]


async def _opcodes(port: int, seconds: float) -> list[int]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    key = base64.b64encode(b"0123456789abcdef").decode("ascii")
    request = (
        f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
    )
    writer.write(request.encode("ascii"))
    await writer.drain()
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
    if b" 101 " not in head:
        raise AssertionError(head)
    found: list[int] = []
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            header = await asyncio.wait_for(reader.readexactly(2), deadline - time.monotonic())
        except TimeoutError:
            break
        opcode = header[0] & 0x0F
        length = header[1] & 0x7F
        if length == 126:
            length = int.from_bytes(await reader.readexactly(2), "big")
        elif length == 127:
            length = int.from_bytes(await reader.readexactly(8), "big")
        if length:
            await reader.readexactly(length)
        found.append(opcode)
    writer.close()
    return found
