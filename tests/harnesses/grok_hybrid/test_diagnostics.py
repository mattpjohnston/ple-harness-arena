import asyncio
import json
from pathlib import Path

from ple_arena.harnesses.grok_hybrid import HARNESS
from ple_arena.harnesses.grok_hybrid.ple_diag import __file__ as toolkit_init
from ple_arena.interface import Harness, Limits, TaskMessage, ToolCall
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
    assert "Diagnostics passed." in outcome.final_message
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
    model = ScriptedModel([ModelReply(content="Done.", model="scripted")])
    outcome = asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))

    assert outcome.error is None
    assert outcome.final_message.startswith("Diagnostics passed.")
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
