"""The egress proxy closes a connection that moves no bytes for 30 minutes
(docs/upstream/protocol.md section 4). Reading the server-sent events as they
arrive keeps the socket draining while the model generates.
"""

from __future__ import annotations

import asyncio
import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any, cast

from ple_arena.interface import ModelReply, ToolCall

_DONE = b"[DONE]"


class StreamingModel:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        *,
        timeout: float = 1800,
        on_delta: Callable[[str], None] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model = model
        self._timeout = timeout
        self._on_delta = on_delta

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> ModelReply:
        if not self._base_url or not self._model:
            raise RuntimeError("MODEL_BASE_URL and MODEL_NAME are required")
        payload: dict[str, object] = {
            "model": self._model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            payload["tools"] = tools
        for key in ("max_tokens", "reasoning_effort"):
            if key in options:
                payload[key] = options[key]
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "text/event-stream",
        }
        url = f"{self._base_url}/chat/completions"
        lines = await asyncio.to_thread(self._read, url, body, headers)
        return _assemble(lines)

    def _read(self, url: str, body: bytes, headers: dict[str, str]) -> list[bytes]:
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        opener = urllib.request.build_opener(_proxy(url))
        lines: list[bytes] = []
        try:
            response = opener.open(request, timeout=self._timeout)
        except urllib.error.HTTPError as exc:
            detail = exc.read(500).decode("utf-8", errors="replace")
            raise RuntimeError(f"model HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"model connection failed: {exc.reason}") from exc
        with response:
            event_name = b""
            while True:
                line = response.readline()
                if not line:
                    break
                stripped = line.strip()
                if not stripped:
                    event_name = b""
                    lines.append(line)
                    continue
                if stripped.startswith(b"event:"):
                    event_name = stripped.split(b":", 1)[1].strip()
                    lines.append(line)
                    continue
                failure = _stream_error(line, event_name)
                if failure is not None:
                    raise RuntimeError(failure)
                lines.append(line)
                text = _delta_text(line)
                if text and self._on_delta is not None:
                    self._on_delta(text)
                if _is_done(line):
                    break
                event_name = b""
        return lines


def model_from_env() -> StreamingModel:
    base = os.environ.get("MODEL_BASE_URL") or os.environ.get("OPENAI_BASE_URL") or ""
    key = os.environ.get("MODEL_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
    name = os.environ.get("MODEL_NAME") or ""
    return StreamingModel(base, key, name)


def _proxy(url: str) -> urllib.request.ProxyHandler:
    if url.startswith(("http://127.0.0.1", "http://localhost")):
        return urllib.request.ProxyHandler({})
    return urllib.request.ProxyHandler()


def _is_done(line: bytes) -> bool:
    data = _data(line)
    return data == _DONE


def _delta_text(line: bytes) -> str:
    event = _event(line)
    if event is None:
        return ""
    choices = event.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    delta = first.get("delta")
    if not isinstance(delta, dict):
        return ""
    content = delta.get("content")
    return content if isinstance(content, str) else ""


def _assemble(lines: list[bytes]) -> ModelReply:
    content = ""
    tools: dict[int, dict[str, str]] = {}
    input_tokens = 0
    output_tokens = 0
    cache_read = 0
    model: str | None = None
    saw_done = False
    for line in lines:
        if _is_done(line):
            saw_done = True
            break
        event = _event(line)
        if event is None:
            continue
        name = event.get("model")
        if isinstance(name, str):
            model = name
        content += _delta_text(line)
        _take_tools(event, tools)
        usage = event.get("usage")
        if isinstance(usage, dict):
            input_tokens = _count(usage.get("prompt_tokens"), input_tokens)
            output_tokens = _count(usage.get("completion_tokens"), output_tokens)
            cache_read = _cached(usage, cache_read)
    if not saw_done:
        raise RuntimeError("stream ended without a finish marker")
    calls = tuple(
        ToolCall(id=item["id"], name=item["name"], arguments=item["arguments"]) for _, item in sorted(tools.items())
    )
    return ModelReply(
        content=content or None,
        tool_calls=calls,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        model=model,
    )


def _take_tools(event: Mapping[str, object], tools: dict[int, dict[str, str]]) -> None:
    choices = event.get("choices")
    if not isinstance(choices, list) or not choices:
        return
    first = choices[0]
    if not isinstance(first, dict):
        return
    delta = first.get("delta")
    if not isinstance(delta, dict):
        return
    raw = delta.get("tool_calls")
    if not isinstance(raw, list):
        return
    for item in raw:
        if not isinstance(item, dict):
            continue
        index = item.get("index")
        if isinstance(index, bool) or not isinstance(index, int):
            continue
        slot = tools.setdefault(index, {"id": "", "name": "", "arguments": ""})
        ident = item.get("id")
        if isinstance(ident, str) and ident and not slot["id"]:
            slot["id"] = ident
        function = item.get("function")
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        arguments = function.get("arguments")
        if isinstance(name, str):
            slot["name"] += name
        if isinstance(arguments, str):
            slot["arguments"] += arguments


def _stream_error(line: bytes, event_name: bytes) -> str | None:
    if event_name != b"error" and not _payload_error(line):
        return None
    detail = _error_detail(line)
    return detail or "model stream error"


def _payload_error(line: bytes) -> bool:
    event = _event(line)
    return event is not None and "error" in event


def _error_detail(line: bytes) -> str:
    event = _event(line)
    if event is None:
        data = _data(line)
        if data is None:
            return ""
        return data.decode("utf-8", errors="replace").strip()
    error = event.get("error", event.get("message"))
    if isinstance(error, str):
        return error
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str):
            return message
    message = event.get("message")
    return message if isinstance(message, str) else ""


def _event(line: bytes) -> dict[str, object] | None:
    data = _data(line)
    if data is None or data == _DONE:
        return None
    try:
        loaded: object = cast(object, json.loads(data))
    except json.JSONDecodeError:
        return None
    if not isinstance(loaded, dict):
        return None
    return {key: value for key, value in loaded.items() if isinstance(key, str)}


def _data(line: bytes) -> bytes | None:
    stripped = line.strip()
    if not stripped.startswith(b"data:"):
        return None
    return stripped[5:].strip()


def _count(value: object, fallback: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return fallback
    return value


def _cached(usage: Mapping[str, object], fallback: int) -> int:
    details = usage.get("prompt_tokens_details")
    if not isinstance(details, dict):
        return fallback
    return _count(details.get("cached_tokens"), fallback)
