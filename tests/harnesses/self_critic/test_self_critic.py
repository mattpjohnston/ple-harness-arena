from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ple_arena.harnesses.self_critic import HARNESS
from ple_arena.interface import Harness, ModelReply, TaskMessage
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel

SPAN = """Design a simply supported steel beam.

The span must be 12 m. This is a hard constraint.

Deliverables:
- /app/beam.md
"""

PASSED = (
    "Critic passed with no hard-constraint defects. "
    "Deliverables: /app/beam.md. "
    "Constraint register: /app/constraint_register.json."
)
TIME_CAP = (
    "Critique time budget ended. Kept the reviewed files with 1 hard-constraint defect. "
    "Deliverables: /app/beam.md. "
    "Constraint register: /app/constraint_register.json."
)
SENTINEL = "WORKER_HISTORY_SENTINEL_9f3a"
DEFECT_DETAIL = "The file says 8 m."
ROOT = Path(__file__).resolve().parents[3]
RESULTS = ROOT / "results" / "w1-self_critic.json"

Reply = ModelReply | Callable[[list[dict[str, Any]]], ModelReply]


def test_harness_satisfies_the_protocol() -> None:
    assert HARNESS.name == "self_critic"
    assert isinstance(HARNESS, Harness)


def test_scripted_run_writes_the_deliverable_the_message_and_usage(tmp_path: Path) -> None:
    outcome, bridge, _clock, model = _run(
        tmp_path,
        SPAN,
        [
            _files("span: 12 m\n", in_tokens=11, out_tokens=7),
            _critique([], in_tokens=13, out_tokens=5),
        ],
    )
    assert (tmp_path / "beam.md").read_text(encoding="utf-8") == "span: 12 m\n"
    assert outcome.final_message == PASSED
    assert outcome.error is None
    assert bridge.usage_records == [("scripted", 11, 7, 0), ("scripted", 13, 5, 0)]
    assert len(bridge.usage_records) == len(model.calls)
    register = json.loads((tmp_path / "constraint_register.json").read_text(encoding="utf-8"))
    assert register["passed"] is True
    assert register["passes"][0]["constraints"][0]["statement"] == "The span must be 12 m."


def test_two_worker_passes_fix_the_hard_constraint(tmp_path: Path) -> None:
    outcome, bridge, _clock, model = _run(tmp_path, SPAN, _two_pass_replies())
    assert _roles(model.calls) == ["worker", "critic", "worker", "critic"]
    assert (tmp_path / "beam.md").read_text(encoding="utf-8") == "span: 12 m\n"
    assert outcome.final_message == PASSED
    assert len(bridge.usage_records) == len(model.calls) == 4


def test_critic_sees_only_the_instruction_and_the_deliverables(tmp_path: Path) -> None:
    def critic_one(messages: list[dict[str, Any]]) -> ModelReply:
        _assert_critic_view(messages, file_text="span: 8 m", banned=(SENTINEL,))
        return _critique([{"constraint_id": "span", "path": "/app/beam.md", "detail": DEFECT_DETAIL}])

    def critic_two(messages: list[dict[str, Any]]) -> ModelReply:
        _assert_critic_view(messages, file_text="span: 12 m", banned=(SENTINEL, "span: 8 m", DEFECT_DETAIL))
        return _critique([])

    outcome, _bridge, _clock, model = _run(
        tmp_path,
        SPAN,
        [
            _files("span: 8 m\n", note=SENTINEL),
            critic_one,
            _files("span: 12 m\n"),
            critic_two,
        ],
    )
    assert outcome.final_message == PASSED
    assert (tmp_path / "beam.md").read_text(encoding="utf-8") == "span: 12 m\n"
    assert len(model.calls) == 4


def test_time_cap_keeps_the_best_reviewed_files(tmp_path: Path) -> None:
    clock = FakeClock(budget_sec=100)

    def critic_two(messages: list[dict[str, Any]]) -> ModelReply:
        user = messages[1]["content"]
        assert isinstance(user, str)
        assert "DROP_THIS" in user
        clock.advance(100)
        return ModelReply(
            content=json.dumps(
                {
                    "constraints": [{"id": "mark", "statement": "Keep the marked line.", "hard": True}],
                    "defects": [
                        {"constraint_id": "mark", "path": "/app/beam.md", "detail": "bad 1"},
                        {"constraint_id": "mark", "path": "/app/beam.md", "detail": "bad 2"},
                        {"constraint_id": "mark", "path": "/app/beam.md", "detail": "bad 3"},
                    ],
                }
            ),
            input_tokens=1,
            output_tokens=1,
            model="scripted",
        )

    outcome, _bridge, _clock, model = _run(
        tmp_path,
        SPAN,
        [
            _files("KEEP_THIS\n"),
            _critique([{"constraint_id": "span", "path": "/app/beam.md", "detail": "still wrong"}]),
            _files("DROP_THIS\n"),
            critic_two,
        ],
        clock=clock,
    )
    assert (tmp_path / "beam.md").read_text(encoding="utf-8") == "KEEP_THIS\n"
    assert outcome.final_message == TIME_CAP
    assert _roles(model.calls) == ["worker", "critic", "worker", "critic"]
    register = json.loads((tmp_path / "constraint_register.json").read_text(encoding="utf-8"))
    assert register["kept_pass"] == 1
    assert register["passed"] is False
    assert [item["hard_defects"] for item in register["passes"]] == [1, 3]


def test_results_file_matches_the_scripted_run(tmp_path: Path) -> None:
    saved = json.loads(RESULTS.read_text(encoding="utf-8"))
    assert saved == scripted_document(tmp_path, commit=saved["commit"])


def scripted_document(tmp_path: Path, commit: str) -> dict[str, Any]:
    outcome, bridge, clock, _model = _run(tmp_path, SPAN, _two_pass_replies())
    text = (tmp_path / "beam.md").read_text(encoding="utf-8")
    register = json.loads((tmp_path / "constraint_register.json").read_text(encoding="utf-8"))
    hard_ok = text == "span: 12 m\n" and outcome.error is None and register["passed"] is True
    score = 1.0 if hard_ok else (0.4 if (tmp_path / "beam.md").is_file() else 0.0)
    return {
        "run_id": "w1-self_critic-scripted",
        "harness": "self_critic",
        "commit": commit,
        "model": "scripted",
        "tasks": [
            {
                "id": "span-hard-constraint",
                "score": score,
                "hard_constraints_met": hard_ok,
                "seconds": clock.elapsed(),
                "first_valid_deliverable_sec": clock.elapsed() if hard_ok else None,
                "input_tokens": sum(record[1] for record in bridge.usage_records),
                "output_tokens": sum(record[2] for record in bridge.usage_records),
                "error": outcome.error,
            }
        ],
        "mean_score": score,
    }


def _two_pass_replies() -> list[Reply]:
    return [
        _files("span: 8 m\n", in_tokens=100, out_tokens=50),
        _critique(
            [{"constraint_id": "span", "path": "/app/beam.md", "detail": DEFECT_DETAIL}],
            in_tokens=200,
            out_tokens=80,
        ),
        _files("span: 12 m\n", in_tokens=180, out_tokens=60),
        _critique([], in_tokens=210, out_tokens=40),
    ]


def _run(
    tmp_path: Path,
    instruction: str,
    replies: Sequence[Reply],
    clock: FakeClock | None = None,
) -> tuple[Any, LocalBridge, FakeClock, ScriptedModel]:
    task = TaskMessage(instruction=instruction)
    bridge = LocalBridge(tmp_path, task)
    used = clock if clock is not None else FakeClock(budget_sec=21600)
    model = ScriptedModel(list(replies))
    outcome = asyncio.run(HARNESS.run(task, bridge, model, used))
    return outcome, bridge, used, model


def _files(content: str, *, note: str | None = None, in_tokens: int = 10, out_tokens: int = 10) -> ModelReply:
    payload: dict[str, Any] = {"files": [{"path": "/app/beam.md", "content": content}]}
    if note is not None:
        payload["note"] = note
    return ModelReply(content=json.dumps(payload), input_tokens=in_tokens, output_tokens=out_tokens, model="scripted")


def _critique(defects: list[dict[str, str]], *, in_tokens: int = 10, out_tokens: int = 10) -> ModelReply:
    body = {
        "constraints": [{"id": "span", "statement": "The span must be 12 m.", "hard": True}],
        "defects": defects,
    }
    return ModelReply(content=json.dumps(body), input_tokens=in_tokens, output_tokens=out_tokens, model="scripted")


def _roles(calls: list[list[dict[str, Any]]]) -> list[str]:
    found: list[str] = []
    for call in calls:
        system = call[0]["content"]
        if not isinstance(system, str):
            found.append("other")
        elif system.startswith("Role: worker"):
            found.append("worker")
        elif system.startswith("Role: critic"):
            found.append("critic")
        else:
            found.append("other")
    return found


def _assert_critic_view(messages: list[dict[str, Any]], *, file_text: str, banned: tuple[str, ...]) -> None:
    assert [message["role"] for message in messages] == ["system", "user"]
    user = messages[1]["content"]
    system = messages[0]["content"]
    assert isinstance(user, str)
    assert isinstance(system, str)
    assert SPAN in user
    assert file_text in user
    blob = system + "\n" + user
    assert "Role: worker" not in blob
    for token in banned:
        assert token not in blob


def _write_results() -> None:
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    with tempfile.TemporaryDirectory() as tmp:
        document = scripted_document(Path(tmp), commit=commit)
    RESULTS.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    _write_results()
