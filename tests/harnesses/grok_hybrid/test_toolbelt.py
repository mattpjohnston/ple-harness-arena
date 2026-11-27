"""The wheel house unpacks inside the scratch directory and does not use the network."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pypdf

from ple_arena.harnesses.grok_hybrid import HARNESS
from ple_arena.harnesses.grok_hybrid.toolbelt import (
    import_check_command,
    missing_solver_wheels,
    task_import_command,
    wheel_root,
)
from ple_arena.interface import ExecResult, ModelReply, TaskMessage, ToolCall
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel


class RecordingBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage) -> None:
        super().__init__(workdir, task)
        self.writes: list[tuple[str, int]] = []
        self.commands: list[str] = []

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        self.writes.append((path, len(content)))
        return await super().write_file(path, content, append=append)

    async def exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        self.commands.append(command)
        return await super().exec(command, timeout_sec)


def test_solver_cache_stays_compact() -> None:
    total = sum(path.stat().st_size for path in wheel_root().rglob("*.whl"))
    assert total < 80_000_000


def test_wheel_house_has_both_python_versions() -> None:
    manifest = json.loads((wheel_root() / "manifest.json").read_text(encoding="utf-8"))
    wheels = manifest["wheels"]
    assert missing_solver_wheels() == []
    for tag in ("cp311", "cp312"):
        for name in [*wheels["py3"], *wheels[tag]]:
            folder = tag if name in wheels[tag] else "py3"
            assert (wheel_root() / folder / name).is_file()
        for prefix in ("shapely-", "numpy-"):
            native = [name for name in wheels[tag] if name.startswith(prefix)]
            assert native
            assert all("manylinux" in name for name in native)
    pulp_312 = [name for name in wheels["cp312"] if name.startswith("pulp-")]
    assert pulp_312
    assert all("manylinux" in name for name in pulp_312)
    assert any(name.startswith("pulp-") for name in wheels["py3"])


def test_toolbelt_installs_in_the_scratch_directory_without_network(tmp_path: Path) -> None:
    task = TaskMessage(
        instruction="Use pulp, shapely, pypdf and openpyxl. Write memo.md.",
        workdir="/app",
    )
    bridge = RecordingBridge(tmp_path, task)
    model = ScriptedModel(
        [
            ModelReply(
                content=None,
                tool_calls=(
                    ToolCall(
                        id="w1",
                        name="write_file",
                        arguments=json.dumps({"path": "memo.md", "content": "Toolbelt check memo.\n"}),
                    ),
                    ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": "Wrote memo.md."})),
                ),
                input_tokens=2,
                output_tokens=1,
                model="scripted",
            )
        ]
    )
    outcome = asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))

    assert outcome.error is None
    limit = task.limits.max_write_bytes
    assert bridge.writes
    assert all(size <= limit for _path, size in bridge.writes)
    wheel_writes = [path for path, _size in bridge.writes if path.startswith(".wheels/") and path.endswith(".whl")]
    assert wheel_writes
    assert any(wheel_writes.count(path) > 1 for path in wheel_writes)
    assert all("pdfplumber" not in path and "ezdxf" not in path for path in wheel_writes)
    assert all("pypi.org" not in command and "files.pythonhosted.org" not in command for command in bridge.commands)
    assert any("127.0.0.1:9" in command for command in bridge.commands)
    assert not any(command.startswith("pip ") or " pip " in command for command in bridge.commands)

    imported = asyncio.run(bridge.exec(import_check_command(), timeout_sec=60))
    assert imported.exit_code == 0, imported.output
    assert (tmp_path / ".wheels" / "site").is_dir()


def test_plain_task_does_not_receive_solver_wheels(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Write memo.md.")
    bridge = RecordingBridge(tmp_path, task)
    model = ScriptedModel(
        [
            ModelReply(
                content=None,
                tool_calls=(
                    ToolCall(
                        id="w1",
                        name="write_file",
                        arguments=json.dumps({"path": "memo.md", "content": "Toolbelt check memo.\n"}),
                    ),
                    ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": "Wrote memo.md."})),
                ),
                input_tokens=2,
                output_tokens=1,
                model="scripted",
            )
        ]
    )
    asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))
    staged = [path for path, _size in bridge.writes if path.startswith((".wheels/", ".toolbelt/"))]
    assert staged == []


def test_named_solver_wheels_land_in_app_wheels(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Solve the dispatch with pulp. Write plan.md.", workdir="/app")
    bridge = RecordingBridge(tmp_path, task)
    model = ScriptedModel(
        [
            ModelReply(
                content=None,
                tool_calls=(
                    ToolCall(
                        id="w1",
                        name="write_file",
                        arguments=json.dumps({"path": "plan.md", "content": "Dispatch plan.\n"}),
                    ),
                    ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": "Wrote plan.md."})),
                ),
                input_tokens=2,
                output_tokens=1,
                model="scripted",
            )
        ]
    )
    asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))
    wheel_writes = [path for path, _size in bridge.writes if path.startswith(".wheels/") and path.endswith(".whl")]
    assert wheel_writes
    assert any("pulp" in path for path in wheel_writes)
    assert all("pdfplumber" not in path and "ezdxf" not in path for path in wheel_writes)
    assert not any(path.startswith(".toolbelt/") for path, _size in bridge.writes)


def test_task_import_ignores_a_harness_only_install(tmp_path: Path) -> None:
    assert "site-packages" in Path(pypdf.__file__).parts
    task = TaskMessage(instruction="Read notes.pdf with pypdf.", workdir="/app")
    bridge = LocalBridge(tmp_path, task)
    result = asyncio.run(bridge.exec(task_import_command("pypdf"), timeout_sec=30))
    assert result.exit_code != 0, result.output
