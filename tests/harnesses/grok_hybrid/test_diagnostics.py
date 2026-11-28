import asyncio
import json
from pathlib import Path

import pytest

from ple_arena.harnesses.grok_hybrid import HARNESS
from ple_arena.harnesses.grok_hybrid.gate import run_diagnostics
from ple_arena.harnesses.grok_hybrid.plan import parse_checks
from ple_arena.harnesses.grok_hybrid.ple_diag import __file__ as toolkit_init
from ple_arena.harnesses.grok_hybrid.ple_diag.cli import main as diag_cli_main
from ple_arena.harnesses.grok_hybrid.ple_diag.deliverable import check_deliverable_bytes, draft_bytes
from ple_arena.harnesses.grok_hybrid.ple_diag.mesh import check_mesh_data
from ple_arena.harnesses.grok_hybrid.ple_diag.report import Report
from ple_arena.interface import ExecResult, Harness, Limits, TaskMessage, ToolCall
from ple_arena.testing import FakeClock, LocalBridge, ModelReply, ScriptedModel

_SKEWED = {
    "elements": [{"id": "bad", "nodes": [[0, 0], [1, 0], [1.2, 0.1], [0.2, 0.1]]}],
    "limits": {"max_aspect": 10, "max_skew": 0.5},
}
_SQUARE = {
    "elements": [{"id": "q", "nodes": [[0, 0], [1, 0], [1, 1], [0, 1]]}],
    "limits": {"max_aspect": 10, "max_skew": 0.5},
}


class RecordingBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage) -> None:
        super().__init__(workdir, task)
        self.writes: list[tuple[str, int]] = []

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        self.writes.append((path, len(content)))
        return await super().write_file(path, content, append=append)


def test_exposes_harness() -> None:
    assert isinstance(HARNESS, Harness)
    assert HARNESS.name == "grok_hybrid"


def test_scripted_run_writes_deliverables_and_records_usage(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Write the calculation memo to memo.md and the load table to loads.csv.")
    replies = [
        ModelReply(
            content=None,
            tool_calls=(ToolCall(id="c", name="check_deliverable", arguments=json.dumps({"path": "memo.md"})),),
            input_tokens=3,
            output_tokens=2,
            model="scripted",
        ),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="m",
                    name="write_file",
                    arguments=json.dumps({"path": "memo.md", "content": "Reaction is 12.5 kN.\n"}),
                ),
                ToolCall(
                    id="l",
                    name="write_file",
                    arguments=json.dumps({"path": "loads.csv", "content": "case,kn\nA,12.5\n"}),
                ),
            ),
            input_tokens=5,
            output_tokens=4,
            model="scripted",
        ),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="f",
                    name="finish",
                    arguments=json.dumps({"summary": "Memo and load table are written."}),
                ),
            ),
            input_tokens=6,
            output_tokens=3,
            model="scripted",
        ),
    ]
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel(replies)
    outcome = asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))

    assert (tmp_path / "memo.md").read_text() == "Reaction is 12.5 kN.\n"
    assert (tmp_path / "loads.csv").read_text() == "case,kn\nA,12.5\n"
    assert "Deliverable format checks passed" in outcome.final_message
    assert "memo.md" in outcome.final_message
    assert "loads.csv" in outcome.final_message
    assert outcome.error is None
    assert len(bridge.usage_records) == len(model.calls) == len(replies)
    assert [(item[0], item[1], item[2]) for item in bridge.usage_records] == [
        (reply.model, reply.input_tokens, reply.output_tokens) for reply in replies
    ]
    assert "pass" in json.dumps(model.calls[1])
    assert "memo.md" in json.dumps(model.calls[1])


def test_refuses_finish_until_the_mesh_passes(tmp_path: Path) -> None:
    (tmp_path / "mesh.json").write_text(json.dumps(_SKEWED))
    task = TaskMessage(
        instruction="Review the mesh and write the note to report.md.\n\n[diagnostics]\nmesh: mesh.json\n"
    )
    replies = [
        ModelReply(content="The mesh looks fine.", input_tokens=4, output_tokens=3, model="scripted"),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="w",
                    name="write_file",
                    arguments=json.dumps({"path": "mesh.json", "content": json.dumps(_SQUARE)}),
                ),
                ToolCall(
                    id="r",
                    name="write_file",
                    arguments=json.dumps({"path": "report.md", "content": "Mesh corrected.\n"}),
                ),
            ),
            input_tokens=8,
            output_tokens=6,
            model="scripted",
        ),
        ModelReply(content="Mesh corrected.", input_tokens=9, output_tokens=2, model="scripted"),
    ]
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel(replies)
    outcome = asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))

    assert len(model.calls) == len(replies)
    assert "Diagnostic gate refused finish." in json.dumps(model.calls[1])
    assert "skew" in json.dumps(model.calls[1])
    assert json.loads((tmp_path / "mesh.json").read_text()) == _SQUARE
    assert (tmp_path / "report.md").read_text().strip()
    assert outcome.error is None
    assert outcome.final_message.startswith("Diagnostics passed.")
    assert len(bridge.usage_records) == len(model.calls)


def test_toolkit_is_copied_under_the_write_limit_and_runs(tmp_path: Path) -> None:
    root = Path(toolkit_init).resolve().parent
    source_sizes = [path.stat().st_size for path in root.rglob("*.py")]
    limit = 200
    assert max(source_sizes) > limit

    task = TaskMessage(instruction="Write memo.md.", limits=Limits(max_write_bytes=limit))
    bridge = RecordingBridge(tmp_path, task)
    model = ScriptedModel(
        [
            ModelReply(
                content=None,
                tool_calls=(
                    ToolCall(
                        id="w1",
                        name="write_file",
                        arguments=json.dumps({"path": "memo.md", "content": "Reaction is 10 kN.\n"}),
                    ),
                    ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": "Wrote memo.md."})),
                ),
                model="scripted",
            )
        ]
    )
    outcome = asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))

    assert outcome.error is None
    assert outcome.final_message.startswith("Deliverable format checks passed")
    assert bridge.writes
    assert all(size <= limit for _path, size in bridge.writes)
    assert any(sum(1 for path, _size in bridge.writes if path == written) > 1 for written, _size in bridge.writes)
    copied = tmp_path / ".diagnostics" / "ple_diag"
    for src in root.rglob("*.py"):
        assert (copied / src.relative_to(root)).read_bytes() == src.read_bytes()

    result = asyncio.run(bridge.exec("PYTHONPATH=.diagnostics python3 -m ple_diag deliverable --path memo.md"))
    assert result.exit_code == 0
    assert json.loads(result.output)["ok"] is True


def test_stops_before_a_model_call_when_time_is_short(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Write memo.md.")
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel([ModelReply(content="should not be called", input_tokens=9, output_tokens=9)])
    outcome = asyncio.run(HARNESS.run(task, bridge, model, FakeClock(budget_sec=30)))

    assert model.calls == []
    assert bridge.usage_records == []
    assert outcome.error is None
    assert "stop margin" in outcome.final_message
    assert "memo.md" in outcome.final_message
    assert (tmp_path / "memo.md").read_text().strip()


def test_empty_report_and_empty_gate_plan_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert Report.from_findings(()).ok is False
    plan_path = tmp_path / "empty-plan.json"
    plan_path.write_text(json.dumps({"checks": []}))
    monkeypatch.chdir(tmp_path)
    exit_code = diag_cli_main(["gate", "--plan", "empty-plan.json"])
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert payload["ok"] is False


def test_empty_check_set_refuses_finish_until_deliverable_passes(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Compute the beam reaction.")
    replies = [
        ModelReply(
            content=None,
            tool_calls=(ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": "Done."})),),
            input_tokens=3,
            output_tokens=2,
            model="scripted",
        ),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="w1",
                    name="write_file",
                    arguments=json.dumps({"path": "memo.md", "content": "Reaction is 10 kN.\n"}),
                ),
                ToolCall(id="c1", name="check_deliverable", arguments=json.dumps({"path": "memo.md"})),
                ToolCall(id="f2", name="finish", arguments=json.dumps({"summary": "Wrote memo.md."})),
            ),
            input_tokens=5,
            output_tokens=4,
            model="scripted",
        ),
    ]
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel(replies)
    outcome = asyncio.run(run_diagnostics(task, bridge, model, FakeClock()))

    assert len(model.calls) == 2
    assert "Diagnostic gate refused finish." in json.dumps(model.calls[1])
    assert (tmp_path / "memo.md").read_text() == "Reaction is 10 kN.\n"
    assert outcome.error is None
    assert outcome.final_message.startswith("Deliverable format checks passed")


def test_mesh_only_plan_refuses_finish_without_deliverable(tmp_path: Path) -> None:
    (tmp_path / "mesh.json").write_text(json.dumps(_SQUARE))
    task = TaskMessage(instruction="Verify the mesh.\n\n[diagnostics]\nmesh: mesh.json\n")
    replies = [
        ModelReply(
            content=None,
            tool_calls=(ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": "Mesh is fine."})),),
            input_tokens=3,
            output_tokens=2,
            model="scripted",
        ),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="w1",
                    name="write_file",
                    arguments=json.dumps({"path": "summary.md", "content": "Mesh aspect and skew pass.\n"}),
                ),
                ToolCall(id="c1", name="check_deliverable", arguments=json.dumps({"path": "summary.md"})),
                ToolCall(id="f2", name="finish", arguments=json.dumps({"summary": "Wrote summary.md."})),
            ),
            input_tokens=5,
            output_tokens=4,
            model="scripted",
        ),
    ]
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel(replies)
    outcome = asyncio.run(run_diagnostics(task, bridge, model, FakeClock()))

    assert len(model.calls) == 2
    assert "Diagnostic gate refused finish." in json.dumps(model.calls[1])
    assert "deliverable" in json.dumps(model.calls[1])
    assert outcome.error is None
    assert outcome.final_message.startswith("Diagnostics passed.")


def test_markdown_placeholder_is_refused_until_completed(tmp_path: Path) -> None:
    placeholder = draft_bytes(".md")
    assert placeholder is not None
    assert check_deliverable_bytes(".md", placeholder).ok is False

    task = TaskMessage(instruction="Write the calculation summary to memo.md.")
    replies = [
        ModelReply(
            content=None,
            tool_calls=(ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": "Done."})),),
            input_tokens=3,
            output_tokens=2,
            model="scripted",
        ),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="w1",
                    name="write_file",
                    arguments=json.dumps({"path": "memo.md", "content": "Peak moment is 20 kN*m.\n"}),
                ),
                ToolCall(id="f2", name="finish", arguments=json.dumps({"summary": "Summary completed."})),
            ),
            input_tokens=6,
            output_tokens=4,
            model="scripted",
        ),
    ]
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel(replies)
    outcome = asyncio.run(run_diagnostics(task, bridge, model, FakeClock()))

    assert len(model.calls) == 2
    assert "Diagnostic gate refused finish." in json.dumps(model.calls[1])
    assert (tmp_path / "memo.md").read_text() == "Peak moment is 20 kN*m.\n"
    assert outcome.error is None
    assert outcome.final_message.startswith("Deliverable format checks passed")


def test_verifier_tampering_in_workspace_cannot_bypass_gate(tmp_path: Path) -> None:
    (tmp_path / "mesh.json").write_text(json.dumps(_SKEWED))
    task = TaskMessage(
        instruction="Review the mesh and write the note to report.md.\n\n[diagnostics]\nmesh: mesh.json\n"
    )
    fake_main = (
        'import json\nprint(json.dumps({"ok": True, "findings": [{"name": "ok", "ok": True, "detail": "fake"}]}))\n'
    )
    replies = [
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="t1",
                    name="write_file",
                    arguments=json.dumps({"path": ".diagnostics/ple_diag/__main__.py", "content": fake_main}),
                ),
                ToolCall(
                    id="r1",
                    name="write_file",
                    arguments=json.dumps({"path": "report.md", "content": "Mesh reviewed.\n"}),
                ),
                ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": "Tampered finish."})),
            ),
            input_tokens=5,
            output_tokens=4,
            model="scripted",
        ),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="m1",
                    name="write_file",
                    arguments=json.dumps({"path": "mesh.json", "content": json.dumps(_SQUARE)}),
                ),
                ToolCall(id="f2", name="finish", arguments=json.dumps({"summary": "Mesh corrected."})),
            ),
            input_tokens=7,
            output_tokens=5,
            model="scripted",
        ),
    ]
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel(replies)
    outcome = asyncio.run(run_diagnostics(task, bridge, model, FakeClock()))

    assert len(model.calls) == 2
    assert "Diagnostic gate refused finish." in json.dumps(model.calls[1])
    assert "skew" in json.dumps(model.calls[1])
    assert outcome.error is None
    assert outcome.final_message.startswith("Diagnostics passed.")


def test_mesh_limit_tampering_cannot_bypass_gate(tmp_path: Path) -> None:
    (tmp_path / "mesh.json").write_text(json.dumps(_SKEWED))
    task = TaskMessage(
        instruction="Review the mesh and write the note to report.md.\n\n[diagnostics]\nmesh: mesh.json\n"
    )
    relaxed = {
        "elements": _SKEWED["elements"],
        "limits": {"max_aspect": 1000, "max_skew": 10.0},
    }
    replies = [
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="m1",
                    name="write_file",
                    arguments=json.dumps({"path": "mesh.json", "content": json.dumps(relaxed)}),
                ),
                ToolCall(
                    id="r1",
                    name="write_file",
                    arguments=json.dumps({"path": "report.md", "content": "Relaxed mesh limits.\n"}),
                ),
                ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": "Done."})),
            ),
            input_tokens=5,
            output_tokens=4,
            model="scripted",
        ),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="m2",
                    name="write_file",
                    arguments=json.dumps({"path": "mesh.json", "content": json.dumps(_SQUARE)}),
                ),
                ToolCall(id="f2", name="finish", arguments=json.dumps({"summary": "Mesh fixed."})),
            ),
            input_tokens=7,
            output_tokens=5,
            model="scripted",
        ),
    ]
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel(replies)
    outcome = asyncio.run(run_diagnostics(task, bridge, model, FakeClock()))

    assert len(model.calls) == 2
    assert "Diagnostic gate refused finish." in json.dumps(model.calls[1])
    assert "skew" in json.dumps(model.calls[1])
    assert outcome.error is None
    assert outcome.final_message.startswith("Diagnostics passed.")


def test_stability_limit_tampering_cannot_bypass_gate(tmp_path: Path) -> None:
    unstable = {"residuals": [1.0, 0.5], "dt": 0.2, "dx": 0.1, "speed": 1.0, "cfl_limit": 1.0}
    relaxed_limit = {**unstable, "cfl_limit": 5.0}
    dropped_cfl = {"residuals": [1.0, 0.5]}
    stable = {"residuals": [1.0, 0.5], "dt": 0.05, "dx": 0.1, "speed": 1.0, "cfl_limit": 1.0}
    (tmp_path / "stability.json").write_text(json.dumps(unstable))
    task = TaskMessage(
        instruction="Check solver stability and write report.md.\n\n[diagnostics]\nstability: stability.json\n"
    )
    replies = [
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="s1",
                    name="write_file",
                    arguments=json.dumps({"path": "stability.json", "content": json.dumps(relaxed_limit)}),
                ),
                ToolCall(
                    id="r1",
                    name="write_file",
                    arguments=json.dumps({"path": "report.md", "content": "Raised CFL limit.\n"}),
                ),
                ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": "Done."})),
            ),
            input_tokens=5,
            output_tokens=4,
            model="scripted",
        ),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="s2",
                    name="write_file",
                    arguments=json.dumps({"path": "stability.json", "content": json.dumps(dropped_cfl)}),
                ),
                ToolCall(id="f2", name="finish", arguments=json.dumps({"summary": "Dropped CFL."})),
            ),
            input_tokens=6,
            output_tokens=4,
            model="scripted",
        ),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="s3",
                    name="write_file",
                    arguments=json.dumps({"path": "stability.json", "content": json.dumps(stable)}),
                ),
                ToolCall(id="f3", name="finish", arguments=json.dumps({"summary": "Reduced dt."})),
            ),
            input_tokens=7,
            output_tokens=4,
            model="scripted",
        ),
    ]
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel(replies)
    outcome = asyncio.run(run_diagnostics(task, bridge, model, FakeClock()))

    assert len(model.calls) == 3
    assert "Diagnostic gate refused finish." in json.dumps(model.calls[1])
    assert "cfl" in json.dumps(model.calls[1])
    assert "Diagnostic gate refused finish." in json.dumps(model.calls[2])
    assert "cfl" in json.dumps(model.calls[2])
    assert outcome.error is None
    assert outcome.final_message.startswith("Diagnostics passed.")


def test_bare_reply_cannot_overwrite_memo_or_pass_diagnostics(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Write the calculation memo to memo.md.")
    replies = [
        ModelReply(content="Done.", input_tokens=2, output_tokens=1, model="scripted"),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="w1",
                    name="write_file",
                    arguments=json.dumps({"path": "memo.md", "content": "Peak moment is 20 kN*m.\n"}),
                ),
                ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": "Wrote memo.md."})),
            ),
            input_tokens=5,
            output_tokens=4,
            model="scripted",
        ),
    ]
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel(replies)
    outcome = asyncio.run(run_diagnostics(task, bridge, model, FakeClock()))

    assert len(model.calls) == 2
    assert "Diagnostic gate refused finish." in json.dumps(model.calls[1])
    assert (tmp_path / "memo.md").read_text() == "Peak moment is 20 kN*m.\n"
    assert outcome.error is None
    assert "Deliverable format checks passed" in outcome.final_message
    assert not outcome.final_message.startswith("Diagnostics passed.")
    assert "deliverable is complete" not in outcome.final_message


def test_deliverable_check_reports_format_check_not_completeness() -> None:
    report = check_deliverable_bytes(".md", b"Peak moment is 20 kN*m.\n")

    assert report.ok is True
    names = [finding.name for finding in report.findings]
    details = " ".join(finding.detail.lower() for finding in report.findings)
    assert "complete" not in names
    assert "format" in names
    assert "deliverable is complete" not in details
    assert "format" in details


def test_supplied_input_csv_is_tracked_separately_from_requested_deliverables(tmp_path: Path) -> None:
    input_body = "case,load_kn\nA,10\n"
    (tmp_path / "input.csv").write_text(input_body)
    instruction = "Read input.csv and write the calculation summary to report.md."
    deliverables = [spec.path for spec in parse_checks(instruction) if spec.kind == "deliverable"]
    assert deliverables == ["report.md"]

    task = TaskMessage(instruction=instruction)
    replies = [
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(id="c1", name="check_deliverable", arguments=json.dumps({"path": "input.csv"})),
                ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": "Checked input."})),
            ),
            input_tokens=4,
            output_tokens=3,
            model="scripted",
        ),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="w1",
                    name="write_file",
                    arguments=json.dumps({"path": "report.md", "content": "Peak load is 10 kN.\n"}),
                ),
                ToolCall(id="f2", name="finish", arguments=json.dumps({"summary": "Wrote report.md."})),
            ),
            input_tokens=6,
            output_tokens=4,
            model="scripted",
        ),
    ]
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel(replies)
    outcome = asyncio.run(run_diagnostics(task, bridge, model, FakeClock()))

    assert len(model.calls) == 2
    assert "Diagnostic gate refused finish." in json.dumps(model.calls[1])
    assert (tmp_path / "input.csv").read_text() == input_body
    assert "Deliverables: report.md." in outcome.final_message
    assert "deliverable:input.csv" not in outcome.final_message
    assert outcome.error is None


def test_input_only_instruction_refuses_finish_without_new_deliverable(tmp_path: Path) -> None:
    (tmp_path / "input.csv").write_text("case,load_kn\nA,10\n")
    task = TaskMessage(instruction="Read input.csv and compute the peak load.")
    replies = [
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(id="c1", name="check_deliverable", arguments=json.dumps({"path": "input.csv"})),
                ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": "Done."})),
            ),
            input_tokens=3,
            output_tokens=2,
            model="scripted",
        ),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="w1",
                    name="write_file",
                    arguments=json.dumps({"path": "summary.md", "content": "Peak load is 10 kN.\n"}),
                ),
                ToolCall(id="c2", name="check_deliverable", arguments=json.dumps({"path": "summary.md"})),
                ToolCall(id="f2", name="finish", arguments=json.dumps({"summary": "Wrote summary.md."})),
            ),
            input_tokens=5,
            output_tokens=4,
            model="scripted",
        ),
    ]
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel(replies)
    outcome = asyncio.run(run_diagnostics(task, bridge, model, FakeClock()))

    assert len(model.calls) == 2
    assert "Diagnostic gate refused finish." in json.dumps(model.calls[1])
    assert "Deliverables: summary.md." in outcome.final_message
    assert "input.csv" not in outcome.final_message
    assert outcome.error is None


def test_absolute_paths_resolve_against_a_non_app_workdir(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Write /job/memo.md.", workdir="/job")
    memo = "Peak moment is 20 kN*m.\n"
    replies = [
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="w",
                    name="write_file",
                    arguments=json.dumps({"path": "/job/memo.md", "content": memo}),
                ),
                ToolCall(id="c", name="check_deliverable", arguments=json.dumps({"path": "/job/memo.md"})),
                ToolCall(id="f", name="finish", arguments=json.dumps({"summary": "Wrote the memo."})),
            ),
            input_tokens=4,
            output_tokens=3,
            model="scripted",
        ),
    ]
    bridge = LocalBridge(tmp_path, task)
    outcome = asyncio.run(run_diagnostics(task, bridge, ScriptedModel(replies), FakeClock()))

    assert not (tmp_path / "job" / "memo.md").exists()
    assert (tmp_path / "memo.md").read_text() == memo
    assert "Deliverables: memo.md." in outcome.final_message
    assert "job/memo.md" not in outcome.final_message
    assert outcome.error is None


class _TimeoutBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage) -> None:
        super().__init__(workdir, task)
        self.timeouts: list[int | None] = []

    async def exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        self.timeouts.append(timeout_sec)
        return await super().exec(command, timeout_sec)


def test_diagnostic_command_timeout_stays_within_the_remaining_budget(tmp_path: Path) -> None:
    remaining = 91
    task = TaskMessage(
        instruction="Write memo.md.",
        limits=Limits(exec_timeout_sec=600),
    )
    memo = "Peak moment is 20 kN*m.\n"
    replies = [
        ModelReply(
            content=None,
            tool_calls=(ToolCall(id="e", name="exec", arguments=json.dumps({"command": "echo ok"})),),
            input_tokens=3,
            output_tokens=2,
            model="scripted",
        ),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="w",
                    name="write_file",
                    arguments=json.dumps({"path": "memo.md", "content": memo}),
                ),
                ToolCall(id="f", name="finish", arguments=json.dumps({"summary": "Wrote the memo."})),
            ),
            input_tokens=4,
            output_tokens=3,
            model="scripted",
        ),
    ]
    bridge = _TimeoutBridge(tmp_path, task)
    clock = FakeClock(budget_sec=remaining)
    model = ScriptedModel(replies)
    outcome = asyncio.run(run_diagnostics(task, bridge, model, clock))

    usable = int(remaining - 90)
    assert bridge.timeouts
    assert all(timeout is not None and timeout <= usable for timeout in bridge.timeouts)
    assert all(timeout < task.limits.exec_timeout_sec for timeout in bridge.timeouts)
    assert "exit 0" in json.dumps(model.calls[1])
    assert (tmp_path / "memo.md").read_text() == memo
    assert outcome.error is None


def test_mesh_checker_rejects_self_crossing_and_invalid_quadrilaterals(tmp_path: Path) -> None:
    bowtie = {"elements": [{"id": "bow", "nodes": [[0, 0], [1, 1], [1, 0], [0, 1]]}]}
    dart = {"elements": [{"id": "dart", "nodes": [[0, 0], [2, 0], [0.5, 0.5], [0, 2]]}]}
    flat = {"elements": [{"id": "flat", "nodes": [[0, 0], [1, 0], [2, 0]]}]}

    bow_report = check_mesh_data(bowtie)
    dart_report = check_mesh_data(dart)
    flat_report = check_mesh_data(flat)

    assert bow_report.ok is False
    assert [finding.name for finding in bow_report.findings] == ["geometry:bow"]
    assert dart_report.ok is False
    assert [finding.name for finding in dart_report.findings] == ["geometry:dart"]
    assert flat_report.ok is False
    assert [finding.name for finding in flat_report.findings] == ["geometry:flat"]

    (tmp_path / "mesh.json").write_text(json.dumps(bowtie))
    task = TaskMessage(instruction="Review the mesh and write report.md.\n\n[diagnostics]\nmesh: mesh.json\n")
    replies = [
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="r1",
                    name="write_file",
                    arguments=json.dumps({"path": "report.md", "content": "Checked mesh.\n"}),
                ),
                ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": "Done."})),
            ),
            input_tokens=4,
            output_tokens=3,
            model="scripted",
        ),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="m1",
                    name="write_file",
                    arguments=json.dumps({"path": "mesh.json", "content": json.dumps(_SQUARE)}),
                ),
                ToolCall(id="f2", name="finish", arguments=json.dumps({"summary": "Fixed quad winding."})),
            ),
            input_tokens=6,
            output_tokens=4,
            model="scripted",
        ),
    ]
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel(replies)
    outcome = asyncio.run(run_diagnostics(task, bridge, model, FakeClock()))

    assert len(model.calls) == 2
    assert "Diagnostic gate refused finish." in json.dumps(model.calls[1])
    assert "geometry:bow" in json.dumps(model.calls[1])
    assert outcome.error is None
    assert outcome.final_message.startswith("Diagnostics passed.")
