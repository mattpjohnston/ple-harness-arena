"""Model clients for the suite runner.

`scripted` replays a fixture. `openai` speaks Chat Completions. Tests never call it.
"""

from __future__ import annotations

import asyncio
import json
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ple_arena.interface import ModelReply, ToolCall
from ple_arena.testing import ScriptedModel

MODEL_ENV = ("MODEL_BASE_URL", "MODEL_API_KEY", "MODEL_NAME")


class MissingModelConfigError(RuntimeError):
    def __init__(self, missing: tuple[str, ...]) -> None:
        self.missing = missing
        super().__init__("missing " + ", ".join(missing))


def require_model_env(env: Mapping[str, str]) -> tuple[str, str, str]:
    missing = tuple(key for key in MODEL_ENV if not env.get(key))
    if missing:
        raise MissingModelConfigError(missing)
    return (env["MODEL_BASE_URL"], env["MODEL_API_KEY"], env["MODEL_NAME"])


def load_scripted(path: Path) -> ScriptedModel:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        msg = f"{path} is not an object"
        raise ValueError(msg)
    turns = raw.get("turns")
    if isinstance(turns, list):
        if not turns:
            msg = f"{path} turns must not be empty"
            raise ValueError(msg)
        return ScriptedModel([_reply_from(item, path) for item in turns])
    return ScriptedModel([_reply_from(raw, path)])


def _reply_from(raw: object, path: Path) -> ModelReply:
    if not isinstance(raw, dict):
        msg = f"{path} turn must be an object"
        raise ValueError(msg)
    content = raw.get("content", "")
    if content is not None and not isinstance(content, str):
        msg = f"{path} content must be a string"
        raise ValueError(msg)
    return ModelReply(
        content=content,
        tool_calls=_fixture_calls(raw.get("tool_calls"), path),
        input_tokens=_count(raw.get("input_tokens", 0), path),
        output_tokens=_count(raw.get("output_tokens", 0), path),
        cache_read_tokens=_count(raw.get("cache_read_tokens", 0), path),
        model="scripted",
    )


def _fixture_calls(raw: object, path: Path) -> tuple[ToolCall, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        msg = f"{path} tool_calls must be a list"
        raise ValueError(msg)
    calls: list[ToolCall] = []
    for item in raw:
        if not isinstance(item, dict):
            msg = f"{path} tool call must be an object"
            raise ValueError(msg)
        name = item.get("name")
        arguments = item.get("arguments", "{}")
        if not isinstance(name, str) or not isinstance(arguments, str):
            msg = f"{path} tool call needs a name and arguments string"
            raise ValueError(msg)
        calls.append(ToolCall(id=str(item.get("id", name)), name=name, arguments=arguments))
    return tuple(calls)


def _count(value: object, path: Path) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        msg = f"{path} token counts must be ints"
        raise ValueError(msg)
    return value


class OpenAIChatModel:
    """OpenAI-compatible Chat Completions over `MODEL_BASE_URL`.

    The suite runner builds this only after `MODEL_BASE_URL`, `MODEL_API_KEY` and
    `MODEL_NAME` are set. Nothing in the test suite calls `complete`.
    """

    def __init__(self, base_url: str, api_key: str, model_name: str) -> None:
        if not base_url or not api_key or not model_name:
            missing = tuple(
                name
                for name, value in (
                    ("MODEL_BASE_URL", base_url),
                    ("MODEL_API_KEY", api_key),
                    ("MODEL_NAME", model_name),
                )
                if not value
            )
            raise MissingModelConfigError(missing)
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._api_key = api_key
        self._model_name = model_name

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> ModelReply:
        payload = chat_payload(self._model_name, messages, tools, options)
        timeout = float(options.get("timeout_sec", 120))
        raw, content_type = await asyncio.to_thread(self._post, payload, timeout)
        return parse_chat_body(raw, self._model_name, content_type)

    def _post(self, payload: dict[str, Any], timeout: float) -> tuple[bytes, str]:
        request = urllib.request.Request(
            self._url,
            data=json.dumps(payload).encode(),
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            content_type = response.headers.get("Content-Type", "")
            return response.read(), content_type


def chat_payload(
    model_name: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    options: Mapping[str, Any],
) -> dict[str, Any]:
    """Chat Completions body. Unknown options, including heartbeat_sec, are not forwarded."""
    payload: dict[str, Any] = {"model": model_name, "messages": messages}
    if tools:
        payload["tools"] = tools
    for key in ("temperature", "max_tokens", "top_p"):
        if key in options:
            payload[key] = options[key]
    if options.get("stream") is True:
        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}
    return payload


def _is_sse(text: str, content_type: str) -> bool:
    if "text/event-stream" in content_type.lower():
        return True
    return text.lstrip().startswith(("data:", "event:", ":"))


def parse_chat_body(raw: bytes, model_name: str, content_type: str = "") -> ModelReply:
    text = raw.decode("utf-8")
    if _is_sse(text, content_type):
        return _parse_reply(_assemble_stream(text), model_name)
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        msg = "model response was not an object"
        raise RuntimeError(msg)
    return _parse_reply(parsed, model_name)


def _assemble_stream(text: str) -> dict[str, Any]:
    content = ""
    tool_calls: list[dict[str, Any]] = []
    usage: dict[str, Any] = {}
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            event = json.loads(data)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        raw_usage = event.get("usage")
        if isinstance(raw_usage, dict):
            usage = raw_usage
        choices = event.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            continue
        delta = choices[0].get("delta")
        if not isinstance(delta, dict):
            continue
        piece = delta.get("content")
        if isinstance(piece, str):
            content += piece
        raw_calls = delta.get("tool_calls")
        if isinstance(raw_calls, list):
            _merge_stream_calls(tool_calls, raw_calls)
    message: dict[str, Any] = {"content": content or None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {"choices": [{"message": message}], "usage": usage}


def _merge_stream_calls(calls: list[dict[str, Any]], deltas: list[object]) -> None:
    for item in deltas:
        if not isinstance(item, dict):
            continue
        index = item.get("index")
        slot = index if isinstance(index, int) else len(calls)
        while len(calls) <= slot:
            calls.append({"id": "", "function": {"name": "", "arguments": ""}})
        current = calls[slot]
        identifier = item.get("id")
        if isinstance(identifier, str) and identifier:
            current["id"] = identifier
        function = item.get("function")
        if not isinstance(function, dict):
            continue
        target = current["function"]
        if isinstance(function.get("name"), str):
            target["name"] += function["name"]
        if isinstance(function.get("arguments"), str):
            target["arguments"] += function["arguments"]


def _parse_reply(body: dict[str, Any], model_name: str) -> ModelReply:
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        msg = "model response had no choices"
        raise RuntimeError(msg)
    message = choices[0].get("message")
    if not isinstance(message, dict):
        msg = "model response had no message"
        raise RuntimeError(msg)
    content = message.get("content")
    if content is not None and not isinstance(content, str):
        content = str(content)
    raw_usage = body.get("usage")
    usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
    details = usage.get("prompt_tokens_details")
    cached = 0
    if isinstance(details, dict) and isinstance(details.get("cached_tokens"), int):
        cached = details["cached_tokens"]
    return ModelReply(
        content=content,
        tool_calls=_tool_calls(message),
        input_tokens=_usage_int(usage, "prompt_tokens"),
        output_tokens=_usage_int(usage, "completion_tokens"),
        cache_read_tokens=cached,
        model=model_name,
    )


def _usage_int(usage: dict[str, Any], key: str) -> int:
    value = usage.get(key, 0)
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _tool_calls(message: dict[str, Any]) -> tuple[ToolCall, ...]:
    raw = message.get("tool_calls") or []
    if not isinstance(raw, list):
        return ()
    calls: list[ToolCall] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        function = item.get("function")
        if not isinstance(function, dict):
            continue
        arguments = function.get("arguments", "")
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments)
        calls.append(ToolCall(id=str(item.get("id", "")), name=str(function.get("name", "")), arguments=arguments))
    return tuple(calls)
