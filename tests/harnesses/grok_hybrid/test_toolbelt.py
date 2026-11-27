from __future__ import annotations

import asyncio
import json
import zipfile
from pathlib import Path

import pulp
import pypdf
import pytest

from ple_arena.harnesses.grok_hybrid import HARNESS
from ple_arena.harnesses.grok_hybrid import toolbelt as toolbelt_module
from ple_arena.harnesses.grok_hybrid.toolbelt import (
    load_pins,
    missing_solver_wheels,
    packages_needed,
    task_import_command,
    wheels_for,
)
from ple_arena.interface import ExecResult, ModelReply, TaskMessage, ToolCall
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel


class RecordingBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage) -> None:
        super().__init__(workdir, task)
        self.writes: list[tuple[str, int]] = []
        self.commands: list[str] = []
        self.timeouts: list[int | None] = []

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        self.writes.append((path, len(content)))
        return await super().write_file(path, content, append=append)

    async def exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        self.commands.append(command)
        self.timeouts.append(timeout_sec)
        return await super().exec(command, timeout_sec)


def test_repo_does_not_commit_wheel_bytes() -> None:
    root = Path(__file__).resolve().parents[3]
    committed = [
        path
        for path in (root / "src" / "ple_arena" / "harnesses" / "grok_hybrid" / "toolbelt").rglob("*")
        if path.suffix == ".whl" and path.is_file()
    ]
    assert committed == []


def test_pins_use_pulp_3_on_both_interpreters() -> None:
    assert missing_solver_wheels() == []
    for tag in ("cp311", "cp312"):
        names = [str(item["filename"]) for item in wheels_for(tag, ("pulp",))]
        assert names == ["pulp-3.3.2-py3-none-any.whl"]
    raw = load_pins()["wheels"]
    assert isinstance(raw, list)
    versions = {str(item["version"]) for item in raw if isinstance(item, dict) and item.get("dist") == "pulp"}
    assert versions == {"3.3.2"}


def test_pinned_pulp_solves_an_lp() -> None:
    assert pulp.__version__ == "3.3.2"
    problem = pulp.LpProblem("probe", pulp.LpMaximize)
    variable = pulp.LpVariable("x", lowBound=0)
    problem += variable
    problem += variable <= 4
    status = problem.solve(pulp.PULP_CBC_CMD(msg=False))
    assert pulp.LpStatus[status] == "Optimal"
    assert pulp.value(variable) == 4


def test_toolbelt_installs_in_the_scratch_directory_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = _plant_pulp(tmp_path / "cache")
    monkeypatch.setattr(toolbelt_module, "_ROOT", cache)
    task = TaskMessage(instruction="Use pulp. Write memo.md.", workdir="/app")
    bridge = RecordingBridge(tmp_path, task)
    outcome = asyncio.run(HARNESS.run(task, bridge, _finish("memo.md", "Toolbelt check memo.\n"), FakeClock()))

    assert outcome.error is None
    wheel_writes = [path for path, _size in bridge.writes if path.startswith(".wheels/") and path.endswith(".whl")]
    assert wheel_writes == [".wheels/pulp-3.3.2-py3-none-any.whl"]
    assert all("pypi.org" not in command and "files.pythonhosted.org" not in command for command in bridge.commands)
    assert any("127.0.0.1:9" in command for command in bridge.commands)
    assert not any(command.startswith("pip ") or " pip " in command for command in bridge.commands)
    imported = asyncio.run(bridge.exec(task_import_command("pulp"), timeout_sec=30))
    assert imported.exit_code == 0, imported.output


def test_plain_task_does_not_receive_solver_wheels(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Write memo.md.")
    bridge = RecordingBridge(tmp_path, task)
    asyncio.run(HARNESS.run(task, bridge, _finish("memo.md", "Toolbelt check memo.\n"), FakeClock()))
    staged = [path for path, _size in bridge.writes if path.startswith((".wheels/", ".toolbelt/"))]
    assert staged == []
    assert packages_needed(task.instruction) == ()


def test_named_solver_wheels_land_in_app_wheels(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _plant_pulp(tmp_path / "cache")
    monkeypatch.setattr(toolbelt_module, "_ROOT", cache)
    task = TaskMessage(instruction="Solve the dispatch with pulp. Write plan.md.", workdir="/app")
    bridge = RecordingBridge(tmp_path, task)
    asyncio.run(HARNESS.run(task, bridge, _finish("plan.md", "Dispatch plan.\n"), FakeClock()))
    wheel_writes = [path for path, _size in bridge.writes if path.endswith(".whl")]
    assert wheel_writes == [".wheels/pulp-3.3.2-py3-none-any.whl"]


def test_short_budget_writes_the_draft_before_any_wheel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _plant_pulp(tmp_path / "cache")
    monkeypatch.setattr(toolbelt_module, "_ROOT", cache)
    task = TaskMessage(instruction="Use pulp. Write: /app/note.md\n", workdir="/app")
    bridge = RecordingBridge(tmp_path, task)
    model = ScriptedModel([])
    asyncio.run(HARNESS.run(task, bridge, model, FakeClock(budget_sec=10)))
    assert bridge.writes
    assert bridge.writes[0][0] == "note.md"
    assert not any(path.startswith(".wheels/") for path, _size in bridge.writes)
    assert (tmp_path / "note.md").is_file()


def test_task_import_ignores_a_harness_only_install(tmp_path: Path) -> None:
    assert "site-packages" in Path(pypdf.__file__).parts
    task = TaskMessage(instruction="Read notes.pdf with pypdf.", workdir="/app")
    bridge = LocalBridge(tmp_path, task)
    result = asyncio.run(bridge.exec(task_import_command("pypdf"), timeout_sec=30))
    assert result.exit_code != 0, result.output


def _finish(path: str, content: str) -> ScriptedModel:
    return ScriptedModel(
        [
            ModelReply(
                content=None,
                tool_calls=(
                    ToolCall(
                        id="w1",
                        name="write_file",
                        arguments=json.dumps({"path": path, "content": content}),
                    ),
                    ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": f"Wrote {path}."})),
                ),
                input_tokens=2,
                output_tokens=1,
                model="scripted",
            )
        ]
    )


def _plant_pulp(cache: Path) -> Path:
    cache.mkdir(parents=True)
    path = cache / "pulp-3.3.2-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("pulp/__init__.py", "VERSION = '3.3.2'\n")
    return cache
