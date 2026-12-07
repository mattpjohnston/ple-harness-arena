from __future__ import annotations

import json
import os
import socket
import sys
import types
import urllib.request
from pathlib import Path
from typing import Any, cast

from ple_arena import harnesses
from ple_arena.arena import models
from ple_arena.interface import Bridge, Clock, ModelClient, Outcome, TaskMessage

_MARKER = os.environ.get("ARENA_SMOKE_NET_MARKER", "")
if _MARKER == "":
    raise RuntimeError("arena smoke bootstrap requires ARENA_SMOKE_NET_MARKER")


def _note_live_call() -> None:
    Path(_MARKER).write_text("live network call\n", encoding="utf-8")


def _refuse(*_args: object, **_kwargs: object) -> Any:
    _note_live_call()
    raise AssertionError("live network call")


urllib.request.urlopen = cast("Any", _refuse)
socket.socket.connect = _refuse
socket.create_connection = cast("Any", _refuse)


class _Harness:
    def __init__(self, name: str) -> None:
        self.name = name

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del bridge, clock
        reply = await model.complete([{"role": "user", "content": task.instruction}])
        return Outcome(final_message=reply.content or "")


class _HarnessModule(types.ModuleType):
    HARNESS: _Harness


def _install(name: str) -> None:
    module = _HarnessModule(f"ple_arena.harnesses.{name}")
    module.HARNESS = _Harness(name)
    sys.modules[module.__name__] = module
    setattr(harnesses, name, module)


def _completion(content: str) -> dict[str, Any]:
    return {
        "model": "reply-model",
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }


def _replies() -> list[dict[str, Any]]:
    ballot = json.dumps({"harness": "right", "rationale": "right held"})
    return [
        _completion("left done"),
        _completion("right done"),
        _completion(ballot),
        _completion(ballot),
    ]


class _Recorder:
    def __init__(self, replies: list[dict[str, Any]]) -> None:
        self._replies = replies
        self._index = 0

    async def send(self, request: dict[str, Any]) -> dict[str, Any]:
        del request
        if self._index >= len(self._replies):
            raise RuntimeError("mock transport ran out of replies")
        reply = self._replies[self._index]
        self._index += 1
        return reply


_RECORDER = _Recorder(_replies())


def _transport_for(spec: models.ModelSpec) -> models.Transport:
    del spec
    return _RECORDER


_install("left")
_install("right")
cast("Any", models).transport_for = _transport_for
