from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

from ple_arena.interface import ModelClient, ModelReply, ToolCall

DEFAULT_BASE_URL = "http://localhost:8000/v1"
DEFAULT_QWEN_MODEL = "Qwen2.5-7B-Instruct"
CLAUDE_COMMAND = ("claude", "-p")
MAX_CLAUDE_JOBS = 2

Post = Callable[[str, dict[str, Any], dict[str, str], float], dict[str, Any]]
CliRun = Callable[[str], str]


class ConfigError(ValueError):
    pass


def endpoint_url(base_url: str) -> str:
    """Chat Completions URL. Rejects userinfo and non-HTTP schemes."""
    parsed = urllib.parse.urlsplit(base_url.strip())
    if parsed.scheme not in {"http", "https"}:
        msg = "base URL must be http or https"
        raise ConfigError(msg)
    if parsed.username is not None or parsed.password is not None:
        msg = "base URL must not carry a user or password"
        raise ConfigError(msg)
    root = base_url.strip().rstrip("/")
    if root.endswith("/chat/completions"):
        return root
    return root + "/chat/completions"


def _urllib_post(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            parsed = json.loads(response.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        msg = f"model request failed: {exc.reason}"
        raise RuntimeError(msg) from exc
    if not isinstance(parsed, dict):
        msg = "model response was not an object"
        raise RuntimeError(msg)
    return parsed


class LocalQwenModel:
    """OpenAI-compatible Chat Completions with no API key."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        model: str = DEFAULT_QWEN_MODEL,
        post: Post | None = None,
    ) -> None:
        self.base_url = base_url
        self.model = model
        self._url = endpoint_url(base_url)
        self._post = post or _urllib_post

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> ModelReply:
        payload: dict[str, Any] = {"model": self.model, "messages": messages}
        if tools:
            payload["tools"] = tools
        for key in ("temperature", "max_tokens", "top_p"):
            if key in options:
                payload[key] = options[key]
        timeout = float(options.get("timeout_sec", 120))
        headers = {"Content-Type": "application/json"}
        body = await asyncio.to_thread(self._post, self._url, payload, headers, timeout)
        return _parse_reply(body, self.model)


class _Child:
    def __init__(self) -> None:
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._drop = False

    def attach(self, proc: subprocess.Popen[str]) -> None:
        with self._lock:
            self._proc = proc
            drop = self._drop
        if drop:
            proc.kill()

    def kill(self) -> None:
        with self._lock:
            self._drop = True
            proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.kill()

    def clear(self) -> None:
        with self._lock:
            self._proc = None


def _spawn(prompt: str, timeout: float, child: _Child) -> str:
    proc = subprocess.Popen(
        CLAUDE_COMMAND,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    child.attach(proc)
    try:
        stdout, stderr = proc.communicate(input=prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        _stdout, _stderr = proc.communicate()
        msg = "claude timed out"
        raise RuntimeError(msg) from None
    finally:
        child.clear()
    if proc.returncode != 0:
        detail = stderr.strip() or "claude exited"
        msg = f"claude failed: {detail}"
        raise RuntimeError(msg)
    return stdout


_JOBS = threading.Semaphore(MAX_CLAUDE_JOBS)


def _limited(func: Callable[[], str]) -> str:
    _JOBS.acquire()
    try:
        return func()
    finally:
        _JOBS.release()


class ClaudeCliModel:
    """One `claude -p` job per completion, at most two at a time."""

    def __init__(self, run: CliRun | None = None) -> None:
        self._run = run

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> ModelReply:
        del tools
        timeout = float(options.get("timeout_sec", 120))
        prompt = transcript(messages)
        runner = self._run
        child = _Child()

        def work() -> str:
            if runner is None:
                return _spawn(prompt, timeout, child)
            return runner(prompt)

        task = asyncio.ensure_future(asyncio.to_thread(_limited, work))
        try:
            text = await task
        except asyncio.CancelledError:
            child.kill()
            raise
        return ModelReply(content=text, model="claude-cli")


def transcript(messages: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for message in messages:
        role = message.get("role", "user")
        content = message.get("content", "")
        if not isinstance(content, str):
            content = json.dumps(content)
        lines.append(f"{role}: {content}")
    return "\n".join(lines)


def _parse_reply(body: Mapping[str, Any], model_name: str) -> ModelReply:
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
    usage: Mapping[str, Any] = raw_usage if isinstance(raw_usage, Mapping) else {}
    details = usage.get("prompt_tokens_details")
    cached = 0
    cached_raw = details.get("cached_tokens") if isinstance(details, Mapping) else None
    if isinstance(cached_raw, int) and not isinstance(cached_raw, bool):
        cached = cached_raw
    return ModelReply(
        content=content,
        tool_calls=_tool_calls(message),
        input_tokens=_usage_int(usage, "prompt_tokens"),
        output_tokens=_usage_int(usage, "completion_tokens"),
        cache_read_tokens=cached,
        model=model_name,
    )


def _usage_int(usage: Mapping[str, Any], key: str) -> int:
    value = usage.get(key, 0)
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _tool_calls(message: Mapping[str, Any]) -> tuple[ToolCall, ...]:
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


def build_model(
    adapter: str, *, base_url: str, model: str, post: Post | None = None, run: CliRun | None = None
) -> ModelClient:
    if adapter == "qwen":
        return LocalQwenModel(base_url=base_url, model=model, post=post)
    if adapter == "claude":
        return ClaudeCliModel(run=run)
    msg = f"unknown adapter {adapter}"
    raise ConfigError(msg)


def main(argv: list[str] | None = None, *, post: Post | None = None, run: CliRun | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        model = build_model(args.adapter, base_url=args.base_url, model=args.model, post=post, run=run)
    except ConfigError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    if args.prompt is None:
        target = args.base_url if args.adapter == "qwen" else "claude -p"
        sys.stdout.write(f"adapter={args.adapter} target={target} auth=none jobs<={MAX_CLAUDE_JOBS}\n")
        return 0
    reply = asyncio.run(model.complete([{"role": "user", "content": args.prompt}]))
    text = reply.content or ""
    if not text.endswith("\n"):
        text += "\n"
    sys.stdout.write(text)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ple_arena.suite.real_runner")
    parser.add_argument("--adapter", choices=("qwen", "claude"), required=True)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--model", default=DEFAULT_QWEN_MODEL)
    parser.add_argument("--prompt", default=None)
    return parser


if __name__ == "__main__":
    raise SystemExit(main())
