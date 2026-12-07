from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import cast
from urllib.parse import urlsplit

from ple_arena.interface import Limits, McpServer, TaskMessage

PROTOCOL_VERSION = 1
MAX_IN_FLIGHT = 8
MAX_FRAME_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_WRITE_BYTES = 10_000_000
EVALUATOR_CANCEL_WINDOW_SEC = 10.0
CANCEL_FLUSH_SEC = EVALUATOR_CANCEL_WINDOW_SEC - 1.0
CANCEL_CLEANUP_SEC = EVALUATOR_CANCEL_WINDOW_SEC - CANCEL_FLUSH_SEC - 0.5
MAX_ID_CHARS = 128
MAX_TOKEN = 2**53 - 1
CANCELLED = "cancelled: the time is up"

_FRAME_WRAP = 1024
_B64_ALPHABET = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")


class ProtocolError(Exception):
    pass


@dataclass(frozen=True)
class Cancel:
    reason: str


@dataclass(frozen=True)
class Result:
    id: str
    fields: dict[str, object]


Incoming = TaskMessage | Cancel | Result


def parse_incoming(raw: str) -> Incoming:
    body = _object(raw)
    kind = body.get("type")
    if kind == "task":
        return _task(body)
    if kind == "cancel":
        reason = body.get("reason")
        return Cancel(reason if isinstance(reason, str) else "")
    if kind == "result":
        ident = _require_id(body.get("id"))
        fields = {key: value for key, value in body.items() if key not in {"type", "id"}}
        return Result(ident, fields)
    raise ProtocolError("unknown type")


def request_frame(kind: str, ident: str, fields: dict[str, object]) -> str:
    _require_id(ident)
    if kind == "exec":
        _command(fields.get("command"))
    elif kind in {"read_file", "write_file"}:
        _path(fields.get("path"))
        if kind == "write_file":
            _write_payload(fields.get("content_b64"))
    elif kind == "http":
        _url(fields.get("url"))
    else:
        raise ProtocolError("unknown type")
    payload: dict[str, object] = {"type": kind, "id": ident, **fields}
    return _dumps(payload)


def oneway_frame(kind: str, fields: dict[str, object]) -> str:
    if kind == "log":
        text = fields.get("text")
        if not isinstance(text, str):
            raise ProtocolError("log text")
    elif kind == "usage":
        _usage(
            fields.get("model"),
            fields.get("input_tokens"),
            fields.get("output_tokens"),
            fields.get("cache_read_tokens"),
        )
    elif kind == "done":
        if not isinstance(fields.get("final_message"), str):
            raise ProtocolError("final_message")
    elif kind == "error":
        if not isinstance(fields.get("message"), str):
            raise ProtocolError("error message")
    else:
        raise ProtocolError("unknown type")
    return _dumps({"type": kind, **fields})


def chunk_bytes(content: bytes, limit: int) -> list[bytes]:
    step = max_chunk(limit)
    if not content:
        return [b""]
    return [content[index : index + step] for index in range(0, len(content), step)]


def max_chunk(limit: int) -> int:
    capped = limit if 0 < limit <= DEFAULT_MAX_WRITE_BYTES else DEFAULT_MAX_WRITE_BYTES
    by_frame = ((_FRAME_BUDGET) // 4) * 3
    return max(1, min(capped, by_frame))


def b64encode(data: bytes) -> str:
    return base64.standard_b64encode(data).decode("ascii")


def b64decode(value: object) -> bytes | None:
    if not isinstance(value, str) or len(value) % 4 != 0:
        return None
    if value and any(char not in _B64_ALPHABET for char in value):
        return None
    try:
        return base64.standard_b64decode(value)
    except ValueError:
        return None


_FRAME_BUDGET = MAX_FRAME_BYTES - _FRAME_WRAP


def _dumps(payload: dict[str, object]) -> str:
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(text.encode("utf-8")) > MAX_FRAME_BYTES:
        raise ProtocolError("frame exceeds 16 MiB")
    return text


def _object(raw: str) -> dict[str, object]:
    try:
        loaded: object = cast(object, json.loads(raw))
    except json.JSONDecodeError as exc:
        raise ProtocolError("invalid json") from exc
    if not isinstance(loaded, dict):
        raise ProtocolError("not an object")
    body: dict[str, object] = {}
    for key, value in loaded.items():
        if not isinstance(key, str):
            raise ProtocolError("not an object")
        body[key] = value
    return body


def _task(body: dict[str, object]) -> TaskMessage:
    protocol = body.get("protocol")
    if protocol != PROTOCOL_VERSION:
        raise ProtocolError("protocol")
    instruction = body.get("instruction")
    if not isinstance(instruction, str):
        raise ProtocolError("instruction")
    workdir = body.get("workdir")
    session = body.get("session")
    return TaskMessage(
        instruction=instruction,
        workdir=workdir if isinstance(workdir, str) and workdir else "/app",
        session=session if isinstance(session, str) else "",
        limits=_limits(body.get("limits")),
        mcp_servers=_servers(body.get("mcp_servers")),
    )


def _limits(value: object) -> Limits:
    if not isinstance(value, dict):
        return Limits()
    raw: dict[str, object] = {key: item for key, item in value.items() if isinstance(key, str)}
    return Limits(
        agent_timeout_sec=_timeout(raw.get("agent_timeout_sec")),
        exec_timeout_sec=_positive(raw.get("exec_timeout_sec"), 600),
        max_output_bytes=_positive(raw.get("max_output_bytes"), 100_000),
        max_write_bytes=_positive(raw.get("max_write_bytes"), DEFAULT_MAX_WRITE_BYTES),
    )


def _timeout(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _positive(value: object, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return default
    return value


def _servers(value: object) -> tuple[McpServer, ...]:
    if not isinstance(value, list):
        return ()
    found: list[McpServer] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        url = item.get("url")
        if not isinstance(name, str) or not isinstance(url, str) or not name or not url:
            continue
        transport = item.get("transport")
        found.append(
            McpServer(name=name, url=url, transport=transport if isinstance(transport, str) else "streamable-http")
        )
    return tuple(found)


def _require_id(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_ID_CHARS:
        raise ProtocolError("id")
    _utf8(value, "id")
    return value


def _command(value: object) -> None:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ProtocolError("command")
    _utf8(value, "command")


def _path(value: object) -> None:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ProtocolError("path")
    _utf8(value, "path")


def _url(value: object) -> None:
    if not isinstance(value, str) or not value:
        raise ProtocolError("url")
    _utf8(value, "url")
    path = urlsplit(value).path
    if any(segment in {".", ".."} for segment in path.split("/")):
        raise ProtocolError("url")
    lowered = path.lower()
    if "\\" in path or "%2f" in lowered or "%5c" in lowered or ";" in path or "%3b" in lowered:
        raise ProtocolError("url")


def _write_payload(value: object) -> None:
    if not isinstance(value, str):
        raise ProtocolError("content_b64")
    raw = b64decode(value)
    if raw is None:
        raise ProtocolError("content_b64")
    if len(raw) > DEFAULT_MAX_WRITE_BYTES:
        raise ProtocolError("write_file payload over 10 MB")


def _usage(model: object, incoming: object, outgoing: object, cached: object) -> None:
    if model is not None and not isinstance(model, str):
        raise ProtocolError("model")
    for count in (incoming, outgoing, cached):
        if isinstance(count, bool) or not isinstance(count, int) or count < 0 or count > MAX_TOKEN:
            raise ProtocolError("tokens")


def _utf8(value: str, label: str) -> None:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ProtocolError(label) from exc
