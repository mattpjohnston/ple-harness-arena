from __future__ import annotations

import asyncio
import contextlib
import io
import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from ple_arena.arena.cli import main
from ple_arena.arena.models import (
    CommandTarget,
    EndpointTarget,
    HttpTransport,
    authorization_header,
    build_judge_panel,
    load_judge_specs,
    load_model_spec,
    model_factory,
    parse_model_spec,
)
from ple_arena.arena.types import ArenaTask, Ballot, TaskGrade
from ple_arena.interface import Bridge, Clock, ModelClient, ModelReply, Outcome, TaskMessage, ToolCall
from ple_arena.testing import ScriptedModel

_ENDPOINT = "http://127.0.0.1:9/v1/chat/completions"
_ECHO = """
import json, sys
request = json.load(sys.stdin)
assert request["temperature"] == 0
assert request["metadata"]["harness"] == "tree"
assert request["metadata"]["task_id"] == "beam"
content = request["messages"][0]["content"]
json.dump(
    {
        "model": request["model"],
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 1},
    },
    sys.stdout,
)
"""


@pytest.fixture(autouse=True)
def no_live_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("live network call")

    monkeypatch.setattr(urllib.request, "urlopen", boom)


class _Recorder:
    def __init__(self, replies: list[dict[str, Any]]) -> None:
        self.replies = replies
        self.requests: list[dict[str, Any]] = []

    async def send(self, request: dict[str, Any]) -> dict[str, Any]:
        self.requests.append(request)
        index = len(self.requests) - 1
        if index >= len(self.replies):
            raise RuntimeError("mock transport ran out of replies")
        return self.replies[index]


class _Body:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def read(self) -> bytes:
        return self.payload

    def __enter__(self) -> _Body:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class _Ask:
    def __init__(self) -> None:
        self.name = "solo"
        self.seen: str | None = None

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del bridge, clock
        reply = await model.complete(
            [{"role": "user", "content": task.instruction}],
            [{"type": "function", "function": {"name": "exec"}}],
        )
        self.seen = reply.content
        return Outcome(final_message=reply.content or "")


class _Named:
    def __init__(self, name: str) -> None:
        self.name = name

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del bridge, clock
        await model.complete([{"role": "user", "content": task.instruction}])
        return Outcome(final_message=self.name)


def _completion(
    content: str,
    *,
    tool_calls: list[dict[str, Any]] | None = None,
    model: str = "reply-model",
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "model": model,
        "choices": [{"message": message}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 4, "prompt_tokens_details": {"cached_tokens": 1}},
    }


def _endpoint_config(model: str = "candidate-model", *, family: str = "candidate") -> dict[str, Any]:
    return {
        "family": family,
        "model": model,
        "endpoint": _ENDPOINT,
        "params": {"temperature": 0},
        "api_key_env": "MODEL_API_KEY",
    }


def _idle(_workdir: Path) -> TaskGrade:
    return TaskGrade(False, 0.0)


def _sealed(_workdir: Path) -> TaskGrade:
    return TaskGrade(True, 1.0)


def test_config_builds_a_client_for_the_named_model(tmp_path: Path) -> None:
    path = tmp_path / "model.json"
    path.write_text(json.dumps(_endpoint_config()), encoding="utf-8")
    spec = load_model_spec(path)
    assert spec.family == "candidate"
    assert spec.model == "candidate-model"
    assert isinstance(spec.target, EndpointTarget)
    assert spec.target.url == _ENDPOINT
    assert spec.params == {"temperature": 0}
    assert spec.api_key_env == "MODEL_API_KEY"
    client = model_factory(spec, _Recorder([]))("tree", "beam")
    assert isinstance(client, ModelClient)


def test_config_accepts_a_command() -> None:
    spec = parse_model_spec(
        {
            "family": "candidate",
            "model": "claude-opus-5-5",
            "command": ["agentjob", "model"],
            "params": {"temperature": 0},
        }
    )
    assert isinstance(spec.target, CommandTarget)
    assert spec.target.argv == ("agentjob", "model")
    assert spec.params == {"temperature": 0}


def test_config_rejects_mixed_or_missing_targets() -> None:
    both = _endpoint_config()
    both["command"] = ["agentjob", "model"]
    missing = {"family": "candidate", "model": "candidate-model", "params": {}}
    with pytest.raises(ValueError, match="exactly one"):
        parse_model_spec(both)
    with pytest.raises(ValueError, match="exactly one"):
        parse_model_spec(missing)


def test_config_rejects_a_non_http_endpoint() -> None:
    file_url = _endpoint_config()
    file_url["endpoint"] = "file:///tmp/secret"
    with pytest.raises(ValueError, match="http"):
        parse_model_spec(file_url)
    with_password = _endpoint_config()
    with_password["endpoint"] = "http://user:secret@127.0.0.1/v1"
    with pytest.raises(ValueError, match="user or password"):
        parse_model_spec(with_password)


def test_mock_transport_round_trip_returns_the_canned_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_API_KEY", "test-key")
    spec = parse_model_spec(_endpoint_config())
    tool_calls = [{"id": "call-1", "type": "function", "function": {"name": "exec", "arguments": '{"cmd": "true"}'}}]
    recorder = _Recorder([_completion("canned", tool_calls=tool_calls)])
    client = model_factory(spec, recorder)("tree", "beam")
    reply = asyncio.run(
        client.complete(
            [{"role": "user", "content": "measure"}],
            [{"type": "function", "function": {"name": "exec"}}],
        )
    )
    assert reply == ModelReply(
        content="canned",
        tool_calls=(ToolCall("call-1", "exec", '{"cmd": "true"}'),),
        input_tokens=3,
        output_tokens=4,
        cache_read_tokens=1,
        model="reply-model",
    )
    request = recorder.requests[0]
    assert request["model"] == "candidate-model"
    assert request["messages"] == [{"role": "user", "content": "measure"}]
    assert request["temperature"] == 0
    assert request["tools"] == [{"type": "function", "function": {"name": "exec"}}]
    assert request["metadata"] == {"family": "candidate", "harness": "tree", "task_id": "beam"}
    assert "test-key" not in json.dumps(request)


def test_client_construction_does_not_read_the_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MODEL_API_KEY", raising=False)
    spec = parse_model_spec(_endpoint_config())
    client = model_factory(spec)("tree", "beam")
    assert isinstance(client, ModelClient)


def test_authorization_header_reads_env_when_called() -> None:
    assert authorization_header(None, {"MODEL_API_KEY": "test-key"}) == {}
    assert authorization_header("MODEL_API_KEY", {"MODEL_API_KEY": "test-key"}) == {"Authorization": "Bearer test-key"}
    with pytest.raises(RuntimeError, match=r"^MODEL_API_KEY is unset$"):
        authorization_header("MODEL_API_KEY", {})


def test_http_transport_puts_the_key_in_the_header_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_API_KEY", "test-key")
    seen: list[urllib.request.Request] = []

    def opener(req: urllib.request.Request, timeout: float) -> _Body:
        seen.append(req)
        assert timeout == 120.0
        return _Body(json.dumps(_completion("ok")).encode())

    transport = HttpTransport(_ENDPOINT, "MODEL_API_KEY", opener)
    raw = asyncio.run(transport.send({"model": "candidate-model", "messages": []}))
    assert raw["choices"][0]["message"]["content"] == "ok"
    request = seen[0]
    assert request.get_header("Authorization") == "Bearer test-key"
    body = request.data
    assert isinstance(body, bytes)
    assert b"test-key" not in body


def test_command_config_round_trip_stays_local() -> None:
    spec = parse_model_spec(
        {
            "family": "candidate",
            "model": "echo",
            "command": [sys.executable, "-c", _ECHO],
            "params": {"temperature": 0},
        }
    )
    client = model_factory(spec)("tree", "beam")
    reply = asyncio.run(client.complete([{"role": "user", "content": "ping"}]))
    assert reply.content == "ping"
    assert reply.model == "echo"
    assert (reply.input_tokens, reply.output_tokens) == (2, 1)


def test_judge_panel_from_config_names_each_family(tmp_path: Path) -> None:
    path = tmp_path / "judges.json"
    path.write_text(
        json.dumps(
            {"judges": [_endpoint_config("model-a", family="family-a"), _endpoint_config("model-b", family="family-b")]}
        ),
        encoding="utf-8",
    )
    recorder = _Recorder([_completion(json.dumps({"harness": "beta", "rationale": "beta held"}))])
    panel = build_judge_panel(load_judge_specs(path), recorder)
    assert [judge.name for judge in panel] == ["family-a", "family-b"]
    ballot = asyncio.run(panel[0].vote("case text"))
    assert ballot == Ballot("beta", "beta held")
    assert recorder.requests[0]["model"] == "model-a"
    assert recorder.requests[0]["messages"][0]["content"].startswith("case text")


def test_judge_panel_rejects_duplicate_families() -> None:
    specs = (
        parse_model_spec(_endpoint_config("model-a", family="same")),
        parse_model_spec(_endpoint_config("model-b", family="same")),
    )
    with pytest.raises(ValueError, match="distinct"):
        build_judge_panel(specs, _Recorder([]))


def test_cli_model_factory_flag_completes_through_the_mock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_API_KEY", "test-key")
    path = tmp_path / "model.json"
    path.write_text(json.dumps(_endpoint_config()), encoding="utf-8")
    recorder = _Recorder([_completion("from-mock")])
    harness = _Ask()
    code = main(
        ["run", "--harnesses", "solo", "--model-factory", str(path)],
        tasks=(ArenaTask("job", TaskMessage(instruction="measure the beam"), _idle),),
        harness_loader=lambda _name: harness,
        transport=recorder,
    )
    assert code == 0
    assert harness.seen == "from-mock"
    request = recorder.requests[0]
    assert request["model"] == "candidate-model"
    assert request["messages"][0]["content"] == "measure the beam"
    assert "test-key" not in json.dumps(request)


def test_cli_judges_flag_sends_votes_through_the_mock(tmp_path: Path) -> None:
    path = tmp_path / "judges.json"
    path.write_text(
        json.dumps(
            {
                "judges": [
                    _endpoint_config("model-a", family="family-a"),
                    _endpoint_config("model-b", family="family-b"),
                ]
            }
        ),
        encoding="utf-8",
    )
    recorder = _Recorder(
        [
            _completion(json.dumps({"harness": "beta", "rationale": "beta held"})),
            _completion(json.dumps({"harness": "beta", "rationale": "agree"})),
        ]
    )
    harnesses = {"alpha": _Named("alpha"), "beta": _Named("beta")}

    def factory(_harness: str, _task_id: str) -> ScriptedModel:
        return ScriptedModel([ModelReply(content="done")])

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = main(
            ["run", "--harnesses", "alpha,beta", "--judges", str(path), "--judge-margin", "0"],
            model_factory=factory,
            tasks=(ArenaTask("job", TaskMessage(instruction="do the job"), _sealed),),
            harness_loader=lambda name: harnesses[name],
            transport=recorder,
        )
    assert code == 0
    report = buffer.getvalue()
    assert "Winner: beta." in report
    assert "family-a" in report
    assert "family-b" in report
    assert [request["model"] for request in recorder.requests] == ["model-a", "model-b"]
    assert "Compare the harnesses" in recorder.requests[0]["messages"][0]["content"]
