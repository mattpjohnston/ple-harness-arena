from __future__ import annotations

import asyncio
from typing import Any, Protocol, cast

from ple_arena.interface import ExecResult, HttpResult, Limits
from ple_arena.serve.protocol import (
    CANCELLED,
    MAX_IN_FLIGHT,
    Cancel,
    ProtocolError,
    Result,
    b64decode,
    b64encode,
    chunk_bytes,
    oneway_frame,
    parse_incoming,
    request_frame,
)


class Sender(Protocol):
    async def send(self, message: str) -> None: ...


class CancelClock(Protocol):
    def cancel(self) -> None: ...


class _Flight:
    def __init__(self) -> None:
        loop = asyncio.get_running_loop()
        self.ack: asyncio.Future[dict[str, object]] = loop.create_future()
        self.harness: asyncio.Future[dict[str, object]] = loop.create_future()


class ProtocolBridge:
    def __init__(self, socket: Sender, clock: CancelClock, limits: Limits) -> None:
        self._socket = socket
        self._clock = clock
        self._write_limit = limits.max_write_bytes
        self._slots = asyncio.Semaphore(MAX_IN_FLIGHT)
        self._send_lock = asyncio.Lock()
        self._inflight: dict[str, _Flight] = {}
        self._next = 0
        self.cancelled = False
        self._stopped = asyncio.Event()
        self.logs: list[str] = []

    def feed(self, raw: str) -> None:
        try:
            incoming = parse_incoming(raw)
        except ProtocolError:
            return
        if isinstance(incoming, Cancel):
            self.fail_all(CANCELLED)
            return
        if isinstance(incoming, Result):
            flight = self._inflight.get(incoming.id)
            if flight is None:
                return
            self._fulfill(flight, incoming.fields)

    def fail_all(self, error: str) -> None:
        self.cancelled = True
        self._stopped.set()
        self._clock.cancel()
        for flight in list(self._inflight.values()):
            self._fulfill(flight, {"ok": False, "error": error})

    async def until_cancelled(self) -> None:
        await self._stopped.wait()

    async def exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        fields: dict[str, object] = {"command": command}
        if timeout_sec is not None:
            fields["timeout_sec"] = timeout_sec
        return _exec_result(await self._request("exec", fields))

    async def read_file(self, path: str) -> bytes | None:
        result = await self._request("read_file", {"path": path})
        if result.get("ok") is False:
            return None
        return b64decode(result.get("content_b64"))

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        parts = chunk_bytes(content, self._write_limit)
        for index, part in enumerate(parts):
            fields: dict[str, object] = {
                "path": path,
                "content_b64": b64encode(part),
                "append": True if index else append,
            }
            try:
                result = await self._request("write_file", fields)
            except ProtocolError:
                return False
            if result.get("ok") is False:
                return False
        return True

    async def http(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout_sec: int | None = None,
    ) -> HttpResult:
        fields: dict[str, object] = {"method": method, "url": url}
        if headers:
            fields["headers"] = headers
        if body is not None:
            fields["body_b64"] = b64encode(body)
        if timeout_sec is not None:
            fields["timeout_sec"] = timeout_sec
        return _http_result(await self._request("http", fields))

    async def log(self, text: str) -> None:
        self.logs.append(text)
        await self._send(oneway_frame("log", {"text": text}), survive_cancel=True)

    async def usage(self, model: str | None, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0) -> None:
        try:
            frame = oneway_frame(
                "usage",
                {
                    "model": model,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cache_read_tokens": cache_read_tokens,
                },
            )
        except ProtocolError:
            return
        await self._send(frame, survive_cancel=True)

    async def send_outcome(self, final_message: str, error: str | None) -> None:
        if error is not None:
            await self._send(oneway_frame("error", {"message": error}))
            return
        await self._send(oneway_frame("done", {"final_message": final_message}))

    async def _request(self, kind: str, fields: dict[str, object]) -> dict[str, object]:
        if self.cancelled:
            return {"ok": False, "error": CANCELLED}
        await self._slots.acquire()
        if self.cancelled:
            self._slots.release()
            return {"ok": False, "error": CANCELLED}
        self._next += 1
        ident = str(self._next)
        try:
            frame = request_frame(kind, ident, fields)
        except Exception:
            self._slots.release()
            raise
        flight = _Flight()
        self._inflight[ident] = flight
        flight.ack.add_done_callback(lambda _done: self._release(ident))
        sent = False
        try:
            if self.cancelled:
                self._fulfill(flight, {"ok": False, "error": CANCELLED})
                return await asyncio.shield(flight.harness)
            await self._send(frame)
            sent = True
            return await asyncio.shield(flight.harness)
        except asyncio.CancelledError:
            if not sent:
                self._fulfill(flight, {"ok": False, "error": CANCELLED})
            raise
        except Exception:
            self._fulfill(flight, {"ok": False, "error": "send failed"})
            raise

    def _fulfill(self, flight: _Flight, fields: dict[str, object]) -> None:
        if not flight.harness.done():
            flight.harness.set_result(fields)
        if not flight.ack.done():
            flight.ack.set_result(fields)

    def _release(self, ident: str) -> None:
        self._inflight.pop(ident, None)
        self._slots.release()

    async def _send(self, frame: str, *, survive_cancel: bool = False) -> None:
        task = asyncio.current_task()
        if survive_cancel:
            _park_cancellation(task)
        async with self._send_lock:
            if not survive_cancel and task is not None and task.cancelling():
                raise asyncio.CancelledError
            try:
                await self._socket.send(frame)
            except asyncio.CancelledError:
                await self._finish_cancelled_frame(frame)
                raise

    async def _finish_cancelled_frame(self, frame: str) -> None:
        # drain() runs after transport.write. A prefix may already be in the
        # kernel. Drop only the unsent tail and finish that one frame so the
        # socket stays open for every other request.
        transport = getattr(self._socket, "transport", None)
        if transport is None:
            return
        pending = _drop_pending_writes(transport)
        if pending <= 0 or _text_frame_len(frame) - pending <= 0:
            return
        task = asyncio.current_task()
        parked = _park_cancellation(task)
        try:
            write = getattr(transport, "write", None)
            if write is None:
                return
            write(b"x" * pending)
            drain = getattr(self._socket, "drain", None)
            if drain is not None:
                await drain()
        finally:
            _restore_cancellation(task, parked)


def _park_cancellation(task: asyncio.Task[object] | None) -> int:
    if task is None:
        return 0
    parked = 0
    while task.cancelling():
        task.uncancel()
        parked += 1
    return parked


def _restore_cancellation(task: asyncio.Task[object] | None, parked: int) -> None:
    if task is None:
        return
    for _ in range(parked):
        task.cancel()


def _text_frame_len(frame: str) -> int:
    length = len(frame.encode())
    if length < 126:
        header = 2
    elif length < 65536:
        header = 4
    else:
        header = 10
    return header + length


def _drop_pending_writes(transport: object) -> int:
    size = getattr(transport, "get_write_buffer_size", None)
    pending = size() if callable(size) else 0
    if not isinstance(pending, int):
        pending = 0
    buffer = getattr(transport, "_buffer", None)
    clear = getattr(buffer, "clear", None)
    if clear is not None:
        clear()
    loop = getattr(transport, "_loop", None)
    remove = getattr(loop, "_remove_writer", None)
    fd = getattr(transport, "_sock_fd", None)
    if remove is not None and isinstance(fd, int):
        remove(fd)
    paused = cast(Any, transport)
    if getattr(paused, "_protocol_paused", False):
        paused._protocol_paused = False
        protocol = getattr(paused, "_protocol", None)
        resume = getattr(protocol, "resume_writing", None)
        if resume is not None:
            resume()
    return pending


def _exec_result(fields: dict[str, object]) -> ExecResult:
    if fields.get("ok") is False:
        err = fields.get("error")
        text = err if isinstance(err, str) else ""
        timed_out = fields.get("timed_out") is True or CANCELLED in text
        code = 124 if timed_out else 1
        return ExecResult(exit_code=code, output=text, timed_out=timed_out)
    exit_code = fields.get("exit_code")
    output = fields.get("output")
    code = exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else 1
    text = output if isinstance(output, str) else ""
    return ExecResult(
        exit_code=code,
        output=text,
        truncated=fields.get("truncated") is True,
        timed_out=fields.get("timed_out") is True,
    )


def _http_result(fields: dict[str, object]) -> HttpResult:
    if fields.get("ok") is False:
        err = fields.get("error")
        return HttpResult(ok=False, error=err if isinstance(err, str) else None)
    status = fields.get("status")
    code = status if isinstance(status, int) and not isinstance(status, bool) else 0
    body = b64decode(fields.get("body_b64")) or b""
    return HttpResult(
        ok=True,
        status=code,
        headers=_headers(fields.get("headers")),
        body=body,
        truncated=fields.get("truncated") is True,
    )


def _headers(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    found: dict[str, str] = {}
    for key, item in value.items():
        if isinstance(key, str) and isinstance(item, str):
            found[key] = item
    return found
