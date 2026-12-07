from __future__ import annotations

import asyncio
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

from ple_arena.arena.types import Ballot
from ple_arena.interface import ModelClient, ModelReply, ToolCall

_TIMEOUT_SEC = 120.0
_BALLOT_LINE = 'Reply with a JSON object {"harness": "<name>", "rationale": "<one sentence>"}.'


class Transport(Protocol):
    async def send(self, request: dict[str, Any]) -> dict[str, Any]: ...


@dataclass(frozen=True)
class EndpointTarget:
    url: str


@dataclass(frozen=True)
class CommandTarget:
    argv: tuple[str, ...]


@dataclass(frozen=True)
class ModelSpec:
    family: str
    model: str
    target: EndpointTarget | CommandTarget
    params: dict[str, Any]
    api_key_env: str | None


def require_http_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("endpoint must not include a user or password")
    if parsed.scheme not in {"http", "https"} or parsed.netloc == "":
        raise ValueError("endpoint must be an http or https URL")


def authorization_header(api_key_env: str | None, environ: Mapping[str, str]) -> dict[str, str]:
    if api_key_env is None:
        return {}
    key = environ.get(api_key_env, "")
    if key == "":
        raise RuntimeError(f"{api_key_env} is unset")
    return {"Authorization": f"Bearer {key}"}


def parse_model_spec(raw: object) -> ModelSpec:
    if not isinstance(raw, dict):
        raise ValueError("model config must be an object")
    data = cast("dict[str, Any]", raw)
    api_key_env = data.get("api_key_env")
    if api_key_env is not None and (not isinstance(api_key_env, str) or api_key_env == ""):
        raise ValueError("api_key_env must be an environment variable name")
    return ModelSpec(
        family=_required_text(data, "family"),
        model=_required_text(data, "model"),
        target=_target(data),
        params=_params(data),
        api_key_env=api_key_env,
    )


def load_model_spec(path: Path) -> ModelSpec:
    return parse_model_spec(_read_json(path))


def load_judge_specs(path: Path) -> tuple[ModelSpec, ...]:
    raw = _read_json(path)
    if not isinstance(raw, dict):
        raise ValueError("judge config must be an object")
    judges = raw.get("judges")
    if not isinstance(judges, list):
        raise ValueError("judge config must contain a judges list")
    return tuple(parse_model_spec(item) for item in judges)


def model_factory(spec: ModelSpec, transport: Transport | None = None) -> Callable[[str, str], ModelClient]:
    wire = transport if transport is not None else transport_for(spec)

    def factory(harness: str, task_id: str) -> ModelClient:
        return ConfiguredModel(spec, wire, harness, task_id)

    return factory


def build_judge_panel(
    specs: Sequence[ModelSpec],
    transport: Transport | None = None,
) -> tuple[ModelJudge, ...]:
    if not specs:
        raise ValueError("judge panel is empty")
    families = [spec.family for spec in specs]
    if len(set(families)) != len(families):
        raise ValueError("judge families must be distinct")
    panel: list[ModelJudge] = []
    for spec in specs:
        wire = transport if transport is not None else transport_for(spec)
        panel.append(ModelJudge(spec, wire))
    return tuple(panel)


def transport_for(spec: ModelSpec) -> Transport:
    target = spec.target
    if isinstance(target, EndpointTarget):
        return HttpTransport(target.url, spec.api_key_env)
    return CommandTransport(target.argv)


class ConfiguredModel:
    def __init__(self, spec: ModelSpec, transport: Transport, harness: str, task_id: str) -> None:
        self._spec = spec
        self._transport = transport
        self._harness = harness
        self._task_id = task_id

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> ModelReply:
        body: dict[str, Any] = dict(self._spec.params)
        body.update(options)
        body["model"] = self._spec.model
        body["messages"] = messages
        if tools is not None:
            body["tools"] = tools
        body["metadata"] = {
            "family": self._spec.family,
            "harness": self._harness,
            "task_id": self._task_id,
        }
        return _reply(await self._transport.send(body), self._spec.model)


class ModelJudge:
    def __init__(self, spec: ModelSpec, transport: Transport) -> None:
        self.name = spec.family
        self._client = ConfiguredModel(spec, transport, "", "")

    async def vote(self, case: str) -> Ballot:
        reply = await self._client.complete([{"role": "user", "content": f"{case}\n\n{_BALLOT_LINE}"}])
        return _ballot(self.name, reply.content)


class HttpTransport:
    def __init__(
        self,
        url: str,
        api_key_env: str | None,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        require_http_url(url)
        self._url = url
        self._api_key_env = api_key_env
        self._opener = opener

    async def send(self, request: dict[str, Any]) -> dict[str, Any]:
        payload = json.dumps(request).encode()
        return await asyncio.to_thread(self._post, payload)

    def _post(self, payload: bytes) -> dict[str, Any]:
        headers = {
            "Content-Type": "application/json",
            **authorization_header(self._api_key_env, os.environ),
        }
        req = urllib.request.Request(self._url, data=payload, headers=headers, method="POST")
        opener = self._opener or urllib.request.urlopen
        try:
            with opener(req, timeout=_TIMEOUT_SEC) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"model endpoint returned {exc.code}") from None
        except urllib.error.URLError:
            raise RuntimeError("model endpoint request failed") from None
        if not isinstance(body, bytes):
            raise RuntimeError("model response was not bytes")
        return _json_object(body)


class CommandTransport:
    def __init__(self, argv: tuple[str, ...]) -> None:
        if not argv:
            raise ValueError("command must be a non-empty list of strings")
        self._argv = argv

    async def send(self, request: dict[str, Any]) -> dict[str, Any]:
        proc = await asyncio.create_subprocess_exec(
            *self._argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, _err = await asyncio.wait_for(proc.communicate(json.dumps(request).encode()), _TIMEOUT_SEC)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError("model command timed out") from None
        if out is None:
            raise RuntimeError("model command returned no output")
        if proc.returncode != 0:
            raise RuntimeError(f"model command exited {proc.returncode}")
        return _json_object(out)


def _read_json(path: Path) -> object:
    if not path.is_file():
        raise ValueError(f"config not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _required_text(raw: dict[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or value == "":
        raise ValueError(f"{key} must be a non-empty string")
    return value


def _target(raw: dict[str, Any]) -> EndpointTarget | CommandTarget:
    endpoint = raw.get("endpoint")
    command = raw.get("command")
    if (endpoint is None) == (command is None):
        raise ValueError("model config needs exactly one of endpoint or command")
    if isinstance(endpoint, str):
        require_http_url(endpoint)
        return EndpointTarget(endpoint)
    if endpoint is not None:
        raise ValueError("endpoint must be an http or https URL")
    if not isinstance(command, list) or not command:
        raise ValueError("command must be a non-empty list of strings")
    argv: list[str] = []
    for part in command:
        if not isinstance(part, str) or part == "":
            raise ValueError("command must be a non-empty list of strings")
        argv.append(part)
    return CommandTarget(tuple(argv))


def _params(raw: dict[str, Any]) -> dict[str, Any]:
    value = raw.get("params", {})
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError("params must be an object")
    try:
        encoded = json.dumps(value)
    except TypeError:
        raise ValueError("params must be JSON values") from None
    copied = json.loads(encoded)
    if not isinstance(copied, dict):
        raise ValueError("params must be an object")
    return cast("dict[str, Any]", copied)


def _json_object(payload: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError:
        raise RuntimeError("model response was not JSON") from None
    if not isinstance(parsed, dict):
        raise RuntimeError("model response must be a JSON object")
    return cast("dict[str, Any]", parsed)


def _reply(raw: dict[str, Any], fallback_model: str) -> ModelReply:
    choices = raw.get("choices")
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("model response has no choices")
    first = choices[0]
    if not isinstance(first, dict):
        raise RuntimeError("model response has no choices")
    message = first.get("message")
    if not isinstance(message, dict):
        raise RuntimeError("model response has no message")
    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise RuntimeError("model response content must be text")
    usage_raw = raw.get("usage")
    usage: dict[str, Any] = cast("dict[str, Any]", usage_raw) if isinstance(usage_raw, dict) else {}
    details_raw = usage.get("prompt_tokens_details")
    details: dict[str, Any] = cast("dict[str, Any]", details_raw) if isinstance(details_raw, dict) else {}
    reported = raw.get("model")
    return ModelReply(
        content=content,
        tool_calls=_tool_calls(cast("dict[str, Any]", message)),
        input_tokens=_count(usage.get("prompt_tokens")),
        output_tokens=_count(usage.get("completion_tokens")),
        cache_read_tokens=_count(details.get("cached_tokens")),
        model=reported if isinstance(reported, str) else fallback_model,
    )


def _tool_calls(message: dict[str, Any]) -> tuple[ToolCall, ...]:
    raw = message.get("tool_calls")
    if not raw:
        return ()
    if not isinstance(raw, list):
        raise RuntimeError("tool_calls must be a list")
    calls: list[ToolCall] = []
    for item in raw:
        if not isinstance(item, dict):
            raise RuntimeError("tool call must be an object")
        call_id = item.get("id")
        function = item.get("function")
        if not isinstance(call_id, str) or not isinstance(function, dict):
            raise RuntimeError("tool call must have an id and a function")
        name = function.get("name")
        arguments = function.get("arguments")
        if not isinstance(name, str):
            raise RuntimeError("tool call must name a function")
        text = arguments if isinstance(arguments, str) else json.dumps(arguments)
        calls.append(ToolCall(call_id, name, text))
    return tuple(calls)


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    return int(value)


def _ballot(judge: str, content: str | None) -> Ballot:
    if content is None:
        raise ValueError(f"{judge} vote was not a ballot")
    try:
        parsed = json.loads(_unfence(content))
    except json.JSONDecodeError:
        raise ValueError(f"{judge} vote was not a ballot") from None
    if not isinstance(parsed, dict):
        raise ValueError(f"{judge} vote was not a ballot")
    harness = parsed.get("harness")
    rationale = parsed.get("rationale")
    if not isinstance(harness, str) or harness == "" or not isinstance(rationale, str):
        raise ValueError(f"{judge} vote was not a ballot")
    return Ballot(harness, rationale)


def _unfence(content: str) -> str:
    text = content.strip()
    if not text.startswith("```"):
        return text
    lines = text.splitlines()[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()
