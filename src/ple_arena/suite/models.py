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
    content = raw.get("content", "")
    if not isinstance(content, str):
        msg = f"{path} content must be a string"
        raise ValueError(msg)
    reply = ModelReply(
        content=content,
        input_tokens=_count(raw.get("input_tokens", 0), path),
        output_tokens=_count(raw.get("output_tokens", 0), path),
        cache_read_tokens=_count(raw.get("cache_read_tokens", 0), path),
        model="scripted",
    )
    return ScriptedModel([reply])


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
        payload: dict[str, Any] = {"model": self._model_name, "messages": messages}
        if tools:
            payload["tools"] = tools
        for key in ("temperature", "max_tokens", "top_p"):
            if key in options:
                payload[key] = options[key]
        timeout = float(options.get("timeout_sec", 120))
        body = await asyncio.to_thread(self._post, payload, timeout)
        return _parse_reply(body, self._model_name)

    def _post(self, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        request = urllib.request.Request(
            self._url,
            data=json.dumps(payload).encode(),
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            parsed = json.loads(response.read())
        if not isinstance(parsed, dict):
            msg = "model response was not an object"
            raise RuntimeError(msg)
        return parsed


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
