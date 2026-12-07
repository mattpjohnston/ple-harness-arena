from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from ple_arena.arena.cli import main
from ple_arena.arena.runner import run_arena
from ple_arena.arena.types import ArenaTask, Ballot, TaskGrade
from ple_arena.interface import Bridge, Clock, ModelClient, ModelReply, Outcome, TaskMessage
from ple_arena.testing import ScriptedModel

_ENDPOINT = "http://127.0.0.1:9/v1/chat/completions"
_SECRET = "super-secret-test-key"
_TIMESTAMP_KEYS = frozenset({"started_at", "created_at", "timestamp", "time", "wall_clock"})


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


class _Named:
    def __init__(self, name: str) -> None:
        self.name = name

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, bridge, clock
        await model.complete([{"role": "user", "content": self.name}])
        return Outcome(final_message=self.name)


class _Vote:
    def __init__(self, name: str, choice: str, rationale: str) -> None:
        self.name = name
        self.choice = choice
        self.rationale = rationale

    async def vote(self, case: str) -> Ballot:
        del case
        return Ballot(self.choice, self.rationale)


def _completion(content: str) -> dict[str, Any]:
    return {
        "model": "reply-model",
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }


def _endpoint_config(model: str = "candidate-model", *, family: str = "candidate") -> dict[str, Any]:
    return {
        "family": family,
        "model": model,
        "endpoint": _ENDPOINT,
        "params": {"temperature": 0},
        "api_key_env": "MODEL_API_KEY",
    }


def _sealed(_workdir: Path) -> TaskGrade:
    return TaskGrade(True, 1.0)


def _scripted(_harness: str, _task_id: str) -> ScriptedModel:
    return ScriptedModel([ModelReply(content="done")])


def _keys(value: object) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            found.append(str(key))
            found.extend(_keys(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(_keys(item))
    return found


def _canonical_hash(manifest: dict[str, Any]) -> str:
    document = {
        "harnesses": manifest["harnesses"],
        "judge_margin": manifest["judge_margin"],
        "judges": manifest["judges"],
        "model": manifest["model"],
        "per_tool_call": manifest["per_tool_call"],
        "per_turn": manifest["per_turn"],
        "seed": manifest["seed"],
        "task_ids": manifest["task_ids"],
    }
    payload = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(payload).hexdigest()


def _write_configs(root: Path) -> tuple[Path, Path]:
    model = root / "model.json"
    judges = root / "judges.json"
    model.write_text(json.dumps(_endpoint_config()), encoding="utf-8")
    judges.write_text(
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
    return model, judges


def _replies(ballots: list[tuple[str, str]]) -> list[dict[str, Any]]:
    rows = [_completion("done"), _completion("done")]
    rows.extend(_completion(json.dumps({"harness": harness, "rationale": rationale})) for harness, rationale in ballots)
    return rows


def _run(
    out: Path | None,
    *,
    seed: int,
    margin: str,
    recorder: _Recorder,
    model: Path,
    judges: Path,
) -> str:
    argv = [
        "run",
        "--harnesses",
        "alpha,beta",
        "--model-factory",
        str(model),
        "--judges",
        str(judges),
        "--judge-margin",
        margin,
        "--seed",
        str(seed),
    ]
    if out is not None:
        argv.extend(["--out", str(out)])
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = main(
            argv,
            tasks=(ArenaTask("job", TaskMessage(instruction="do the job"), _sealed),),
            harness_loader=_Named,
            transport=recorder,
        )
    assert code == 0
    return buffer.getvalue()


def test_same_seed_writes_the_manifest_and_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_API_KEY", _SECRET)
    model, judges = _write_configs(tmp_path)
    ballots = [("beta", "beta held"), ("beta", "agree")]
    first = tmp_path / "one"
    second = tmp_path / "two"
    _run(first, seed=7, margin="0", recorder=_Recorder(_replies(ballots)), model=model, judges=judges)
    _run(second, seed=7, margin="0", recorder=_Recorder(_replies(ballots)), model=model, judges=judges)

    manifest_bytes = (first / "manifest.json").read_bytes()
    assert manifest_bytes == (second / "manifest.json").read_bytes()
    assert (first / "report.md").read_bytes() == (second / "report.md").read_bytes()

    manifest = json.loads(manifest_bytes)
    assert _TIMESTAMP_KEYS.isdisjoint(_keys(manifest))
    assert manifest["config_hash"] == _canonical_hash(manifest)
    assert manifest["seed"] == 7
    assert manifest["harnesses"] == ["alpha", "beta"]
    assert manifest["task_ids"] == ["job"]
    assert manifest["model"]["family"] == "candidate"
    assert manifest["model"]["api_key_env"] == "MODEL_API_KEY"
    assert manifest["model"]["params"] == {"temperature": 0}
    assert [item["family"] for item in manifest["judges"]] == ["family-a", "family-b"]
    assert [item["api_key_env"] for item in manifest["judges"]] == ["MODEL_API_KEY", "MODEL_API_KEY"]
    assert [(row["harness"], row["task_id"], row["sealed"]) for row in manifest["results"]] == [
        ("alpha", "job", True),
        ("beta", "job", True),
    ]
    assert manifest["ballots"] == [
        {"harness": "beta", "judge": "family-a", "rationale": "beta held"},
        {"harness": "beta", "judge": "family-b", "rationale": "agree"},
    ]
    assert manifest["outcome"] == "winner"
    assert manifest["winner"] == "beta"
    assert manifest["winning_margin"] == 2
    assert manifest["reason"] == "beta held"
    assert manifest["judge_margin"] == 0

    report = (first / "report.md").read_text(encoding="utf-8")
    assert f"Config hash: {manifest['config_hash']}" in report
    assert "Seed: 7" in report
    assert "Harnesses: alpha, beta" in report
    assert "- alpha: sealed 1/1, mean objective 1.0000, quality 2.0000, mean cost 1.0000" in report
    assert "- beta: sealed 1/1, mean objective 1.0000, quality 2.0000, mean cost 1.0000" in report
    assert "Judges: family-a, family-b" in report
    assert "Judge margin: 0.0000" in report
    assert "Vote margin: 2" in report
    assert "Outcome: Winner: beta" in report
    assert "Reason: beta held" in report
    combined = manifest_bytes.decode() + report
    assert _SECRET not in combined


def test_low_margin_records_abstain(tmp_path: Path) -> None:
    model, judges = _write_configs(tmp_path)
    out = tmp_path / "out"
    ballots = [("alpha", "alpha"), ("beta", "beta")]
    stdout = _run(out, seed=3, margin="1", recorder=_Recorder(_replies(ballots)), model=model, judges=judges)
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    report = (out / "report.md").read_text(encoding="utf-8")
    assert manifest["outcome"] == "abstain"
    assert manifest["winner"] is None
    assert manifest["winning_margin"] == 0
    assert [row["harness"] for row in manifest["ballots"]] == ["alpha", "beta"]
    assert "No clear winner" in report
    assert "The vote margin is below the judge margin." in report
    assert "No clear winner" in stdout

    harnesses = (_Named("alpha"), _Named("beta"))
    task = (ArenaTask("job", TaskMessage(instruction="do the job"), _sealed),)
    split = (_Vote("left", "alpha", "alpha"), _Vote("right", "beta", "beta"))
    abstained = asyncio.run(run_arena(harnesses, task, _scripted, judges=split, judge_margin=1.0))
    assert abstained.panel.ran is True
    assert abstained.panel.winner is None
    assert abstained.panel.winning_margin == 0
    picked = asyncio.run(run_arena(harnesses, task, _scripted, judges=split, judge_margin=0.0))
    assert picked.panel.winner == "alpha"
    assert picked.panel.winning_margin == 0


def test_run_without_out_writes_no_files() -> None:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = main(
            ["run", "--harnesses", "solo"],
            model_factory=_scripted,
            tasks=(ArenaTask("job", TaskMessage(instruction="job"), _sealed),),
            harness_loader=_Named,
        )
    assert code == 0
    assert "solo" in buffer.getvalue()
    assert not (Path.cwd() / "manifest.json").exists()
    assert not (Path.cwd() / "report.md").exists()
