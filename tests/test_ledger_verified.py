from __future__ import annotations

import asyncio
import base64
import io
import json
import zipfile
from collections.abc import Sequence
from pathlib import Path

import pytest

from ple_arena.harnesses.ledger_verified import HARNESS
from ple_arena.harnesses.ledger_verified.harness import MODEL_TURN_CAP, LedgerVerifiedHarness, catalogue_bytes
from ple_arena.interface import Harness, Limits, McpServer, ModelReply, Outcome, TaskMessage, ToolCall
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel

PATH = "/app/out/design.md"
INSTRUCTION = """\
deliverable: /app/out/design.md
unit: stress MPa
residual: required
code: phiMn 0 1
"""


def test_harness_importable() -> None:
    assert HARNESS.name == "ledger_verified"
    assert isinstance(HARNESS, Harness)


def proof(
    *,
    objective: str = "0.50",
    stress: str = "stress=250 MPa",
    equation: str | None = "equation: 100/400 - 1/4",
    code: str = "0.90",
    note: str = "ok",
) -> str:
    lines = [stress, "phiMn,note", f"{code},{note}", f"objective: {objective}"]
    if equation is not None:
        lines.insert(1, equation)
    return "\n".join(lines) + "\n"


def _reply(
    content: str | None,
    path: str = PATH,
    *,
    finish: bool = False,
    inp: int = 10,
    out: int = 4,
    cache: int = 0,
    extra: tuple[ToolCall, ...] = (),
) -> ModelReply:
    calls: list[ToolCall] = []
    if content is not None:
        calls.append(ToolCall("w", "write_file", json.dumps({"path": path, "content": content})))
    calls.extend(extra)
    if finish:
        calls.append(ToolCall("f", "finish", "{}"))
    return ModelReply(None, tuple(calls), inp, out, cache, "scripted")


def _spare() -> ModelReply:
    return ModelReply("unused", (), 99, 99, 0, "scripted")


def _run(
    tmp_path: Path,
    instruction: str,
    replies: Sequence[ModelReply],
    *,
    budget: float | None = 21600,
    wheels: Path | None = None,
    mcp: bool = False,
    limits: Limits | None = None,
    clock: FakeClock | None = None,
) -> tuple[Outcome, LocalBridge, ScriptedModel]:
    servers = (McpServer("docs", "http://127.0.0.1:9/mcp"),) if mcp else ()
    task = TaskMessage(instruction=instruction, mcp_servers=servers, limits=limits or Limits())
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel(list(replies))
    harness = HARNESS if wheels is None else LedgerVerifiedHarness(wheel_source=wheels)
    used = clock if clock is not None else FakeClock(budget)
    outcome = asyncio.run(harness.run(task, bridge, model, used))
    return outcome, bridge, model


def _cost(logs: list[str]) -> dict[str, str]:
    lines = [line for line in logs if line.startswith("cost ")]
    assert len(lines) == 1
    return dict(part.split("=", 1) for part in lines[0].split()[1:])


@pytest.mark.parametrize(
    ("stress", "error", "detail"),
    [
        ("stress=1 Pa", None, None),
        ("stress=10 kN", "gate failed; refused done", "stress declared kN, instruction requires MPa"),
        ("stress=10 psi", "gate failed; refused done", "stress declared psi, instruction requires MPa"),
    ],
)
def test_unit_check_does_not_spend_another_model_turn(
    tmp_path: Path, stress: str, error: str | None, detail: str | None
) -> None:
    first = _reply(proof(stress=stress), finish=True, inp=11, out=7)
    outcome, bridge, model = _run(tmp_path, INSTRUCTION, [first, _spare()])
    assert len(model.calls) == 1
    assert outcome.error == error
    assert bridge.usage_records == [("scripted", 11, 7, 0)]
    if detail is None:
        assert "stress=1 Pa" in (tmp_path / "out" / "design.md").read_text()
        assert "sealed objective=0.5" in "\n".join(bridge.logs)
        return
    assert detail in outcome.final_message
    assert "check=units" in outcome.final_message
    assert "check=residual" not in outcome.final_message
    assert "check=code_column" not in outcome.final_message


@pytest.mark.parametrize(
    ("content", "check", "detail"),
    [
        (proof(equation="equation: 1 - 2"), "residual", "equation residual failed: 1 - 2"),
        (proof(equation=None), "residual", "equation missing"),
        (proof(code="1.5"), "code_column", "phiMn=1.5 outside [0, 1]"),
        (proof(objective="0.50").replace("objective: 0.50\n", ""), "objective", "objective missing"),
    ],
)
def test_failed_proof_returns_the_check_without_another_model_turn(
    tmp_path: Path, content: str, check: str, detail: str
) -> None:
    outcome, _bridge, model = _run(tmp_path, INSTRUCTION, [_reply(content, finish=True), _spare()])
    assert len(model.calls) == 1
    assert outcome.error == "gate failed; refused done"
    assert f"check={check}" in outcome.final_message
    assert detail in outcome.final_message
    assert (tmp_path / "out" / "design.md").is_file()


@pytest.mark.parametrize(
    ("suffix", "content", "detail"),
    [
        (".pdf", "not a pdf", "pdf header missing"),
        (".xlsx", "not a zip", "xlsx package unreadable"),
        (".ifc", "not ifc", "ifc header missing"),
        (".json", "{", "json parse failed"),
        (".csv", "", "csv parse failed"),
    ],
)
def test_file_type_reject_does_not_spend_another_model_turn(
    tmp_path: Path, suffix: str, content: str, detail: str
) -> None:
    path = f"/app/out/note{suffix}"
    outcome, _bridge, model = _run(
        tmp_path,
        f"deliverable: {path}\n",
        [_reply(content, path, finish=True), _spare()],
    )
    assert len(model.calls) == 1
    assert outcome.error == "gate failed; refused done"
    assert "check=file_type" in outcome.final_message
    assert detail in outcome.final_message


def test_same_turn_can_improve_only_a_strictly_higher_objective(tmp_path: Path) -> None:
    replies = [
        _reply(proof(objective="0.40", note="low"), inp=10, out=4),
        _reply(proof(objective="0.70", note="high"), inp=10, out=4),
        _reply(proof(objective="0.20", note="worse"), finish=True, inp=10, out=4),
        _spare(),
    ]
    outcome, bridge, model = _run(tmp_path, INSTRUCTION, replies)
    text = (tmp_path / "out" / "design.md").read_text()
    logs = "\n".join(bridge.logs)
    assert len(model.calls) == 3
    assert outcome.error is None
    assert "high" in text
    assert "objective: 0.70" in text
    assert "worse" not in text
    assert "sealed objective=0.4 seal_by=5400" in logs
    assert "checkpoint keep objective=0.7" in logs
    assert "checkpoint reject objective=0.2" in logs
    assert "sealed objective=0.4" in model.calls[1][1]["content"]
    assert "sealed objective=0.7" in model.calls[2][1]["content"]
    cost = _cost(bridge.logs)
    assert cost["model_turns"] == "3"
    assert cost["verifier_passes"] == "12"
    assert cost["verifier_per_turn"] == "4.000"
    assert cost["tool_bytes"] == str(catalogue_bytes() * 3)
    assert cost["input_tokens"] == "30"
    assert cost["output_tokens"] == "12"
    assert "check=units" not in model.calls[1][1]["content"]


def test_equal_objective_keeps_the_sealed_bytes(tmp_path: Path) -> None:
    replies = [
        _reply(proof(objective="0.40", note="kept")),
        _reply(proof(objective="0.40", note="dropped"), finish=True),
        _spare(),
    ]
    outcome, bridge, model = _run(tmp_path, INSTRUCTION, replies)
    text = (tmp_path / "out" / "design.md").read_text()
    assert len(model.calls) == 2
    assert outcome.error is None
    assert "kept" in text
    assert "dropped" not in text
    assert "checkpoint reject objective=0.4" in "\n".join(bridge.logs)


def test_turn_cap_leaves_the_extra_reply_unsent(tmp_path: Path) -> None:
    replies = [
        _reply(proof(objective=f"0.{index}0", note=f"n{index}"), inp=1, out=1) for index in range(1, MODEL_TURN_CAP + 2)
    ]
    outcome, _bridge, model = _run(tmp_path, INSTRUCTION, replies)
    text = (tmp_path / "out" / "design.md").read_text()
    assert len(model.calls) == MODEL_TURN_CAP
    assert outcome.error is None
    assert "n3" in text
    assert "objective: 0.30" in text
    assert "n4" not in text


def test_passing_draft_already_on_disk_seals_without_a_model_turn(tmp_path: Path) -> None:
    destination = tmp_path / "out"
    destination.mkdir()
    destination.joinpath("design.md").write_text(proof())
    outcome, bridge, model = _run(tmp_path, INSTRUCTION, [_spare()], budget=10)
    assert model.calls == []
    assert outcome.error is None
    assert "unused" not in (tmp_path / "out" / "design.md").read_text()
    cost = _cost(bridge.logs)
    assert cost["model_turns"] == "0"
    assert cost["verifier_passes"] == "4"
    assert cost["verifier_per_turn"] == "0.000"
    assert "sealed objective=0.5 seal_by=5400" in "\n".join(bridge.logs)


def test_low_clock_writes_a_file_and_does_not_call_the_model(tmp_path: Path) -> None:
    outcome, bridge, model = _run(tmp_path, "deliverable: /app/out/design.md\n", [_spare()], budget=10)
    assert model.calls == []
    assert outcome.error == "gate failed; refused done"
    assert (tmp_path / "out" / "design.md").read_text() == "# draft\n"
    assert "check=objective" in outcome.final_message
    cost = _cost(bridge.logs)
    assert cost["model_turns"] == "0"
    assert cost["verifier_passes"] == "1"
    assert cost["verifier_per_turn"] == "0.000"
    assert cost["input_tokens"] == "0"
    assert cost["output_tokens"] == "0"


def test_cost_line_forwards_declared_tokens_and_catalogue_bytes(tmp_path: Path) -> None:
    outcome, bridge, model = _run(
        tmp_path,
        INSTRUCTION,
        [_reply(proof(), finish=True, inp=11, out=7, cache=3)],
        mcp=True,
    )
    assert len(model.calls) == 1
    assert outcome.error is None
    assert bridge.usage_records == [("scripted", 11, 7, 3)]
    cost = _cost(bridge.logs)
    assert cost["model_turns"] == "1"
    assert cost["model_turn_cap"] == str(MODEL_TURN_CAP)
    assert cost["verifier_passes"] == "4"
    assert cost["verifier_per_turn"] == "4.000"
    assert cost["tool_bytes"] == str(catalogue_bytes())
    assert cost["input_tokens"] == "11"
    assert cost["output_tokens"] == "7"
    assert outcome.final_message.endswith(next(line for line in bridge.logs if line.startswith("cost ")))


def test_exec_bytes_are_forwarded_only_on_the_next_turn_and_capped(tmp_path: Path) -> None:
    command = "printf '%s' '" + ("x" * 20000) + "'"
    first = ModelReply(
        None,
        (
            ToolCall("e", "exec", json.dumps({"command": command})),
            ToolCall("w", "write_file", json.dumps({"path": PATH, "content": proof(objective="0.40", note="one")})),
        ),
        5,
        5,
        0,
        "scripted",
    )
    second = _reply(proof(objective="0.60", note="two"), finish=True, inp=6, out=2)
    outcome, bridge, model = _run(tmp_path, INSTRUCTION, [first, second, _spare()])
    user = model.calls[1][1]["content"]
    extra = int(_cost(bridge.logs)["tool_bytes"]) - catalogue_bytes() * 2
    assert len(model.calls) == 2
    assert outcome.error is None
    assert "two" in (tmp_path / "out" / "design.md").read_text()
    assert "exec_exit=0" in user
    assert "x" * 9000 not in user
    assert 0 < extra <= 8001


def test_backtick_path_is_the_deliverable(tmp_path: Path) -> None:
    instruction = "Write `/app/out/design.md` now\nunit: stress MPa\nresidual: required\ncode: phiMn 0 1\n"
    outcome, _bridge, model = _run(tmp_path, instruction, [_reply(proof(), finish=True)])
    assert len(model.calls) == 1
    assert outcome.error is None
    assert (tmp_path / "out" / "design.md").read_text() == proof()


def test_xlsx_package_parses_and_seals(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as package:
        package.writestr("note.txt", "objective: 0.50\n")
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    reply = ModelReply(
        None,
        (
            ToolCall(
                "w",
                "write_file",
                json.dumps({"path": "/app/out/book.xlsx", "content_base64": encoded}),
            ),
            ToolCall("f", "finish", "{}"),
        ),
        8,
        3,
        0,
        "scripted",
    )
    outcome, _bridge, model = _run(tmp_path, "deliverable: /app/out/book.xlsx\n", [reply, _spare()])
    assert len(model.calls) == 1
    assert outcome.error is None
    assert (tmp_path / "out" / "book.xlsx").read_bytes().startswith(b"PK")


def test_staging_twice_leaves_the_same_bytes(tmp_path: Path) -> None:
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    blob = b"proof-wheel-v1"
    (wheels / "proof.whl").write_bytes(blob)
    work = tmp_path / "work"
    work.mkdir()
    instruction = "deliverable: /app/out/design.md\n"
    body = "objective: 0.40\n"
    harness_runs: list[Outcome] = []
    task = TaskMessage(instruction=instruction)
    bridge = LocalBridge(work, task)
    harness = LedgerVerifiedHarness(wheel_source=wheels)
    for _ in range(2):
        model = ScriptedModel([_reply(body, finish=True, inp=3, out=2)])
        harness_runs.append(asyncio.run(harness.run(task, bridge, model, FakeClock())))
    assert [item.error for item in harness_runs] == [None, None]
    assert (work / "tmp" / ".wheels" / "proof.whl").read_bytes() == blob
    assert (work / "out" / "design.md").read_text() == body


def test_late_seal_is_marked_and_an_untimed_task_has_no_deadline(tmp_path: Path) -> None:
    class _Elapsed(FakeClock):
        def elapsed(self) -> float:
            return 6000.0

    late, late_bridge, _late_model = _run(tmp_path, INSTRUCTION, [_reply(proof(), finish=True)], clock=_Elapsed())
    assert late.error is None
    assert "seal_by=5400 elapsed=6000 late" in "\n".join(late_bridge.logs)

    other = tmp_path / "untimed"
    other.mkdir()
    outcome, bridge, _model = _run(
        other,
        "deliverable: /app/out/design.md\n",
        [_reply("objective: 0.20\n", finish=True)],
        limits=Limits(agent_timeout_sec=None),
    )
    assert outcome.error is None
    assert "seal_by=untimed" in "\n".join(bridge.logs)
