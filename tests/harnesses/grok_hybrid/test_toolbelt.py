"""The wheel house unpacks inside the scratch directory and does not use the network."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from ple_arena.harnesses.grok_hybrid import HARNESS
from ple_arena.harnesses.grok_hybrid.toolbelt import DIST_NAMES, wheel_root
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


def test_wheel_house_has_both_python_versions() -> None:
    manifest = json.loads((wheel_root() / "manifest.json").read_text(encoding="utf-8"))
    wheels = manifest["wheels"]
    py3 = {_dist(name) for name in wheels["py3"]}
    for tag in ("cp311", "cp312"):
        have = py3 | {_dist(name) for name in wheels[tag]}
        missing = [package for package, dist in DIST_NAMES.items() if dist not in have]
        assert missing == []
        for name in wheels[tag] + wheels["py3"]:
            assert (wheel_root() / (tag if name in wheels[tag] else "py3") / name).is_file()


def test_toolbelt_installs_in_the_scratch_directory_without_network(tmp_path: Path) -> None:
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
    outcome = asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))

    assert outcome.error is None
    limit = task.limits.max_write_bytes
    assert bridge.writes
    assert all(size <= limit for _path, size in bridge.writes)
    wheel_writes = [path for path, _size in bridge.writes if path.startswith("/tmp/.toolbelt/wheels/")]
    assert wheel_writes
    assert any(wheel_writes.count(path) > 1 for path in wheel_writes)
    assert not any(path.startswith(".toolbelt/") for path, _size in bridge.writes)
    assert all("pypi.org" not in command and "files.pythonhosted.org" not in command for command in bridge.commands)
    assert any("127.0.0.1:9" in command for command in bridge.commands)
    assert any("/tmp/.toolbelt/unpack.py" in command for command in bridge.commands)

    site = tmp_path / "tmp" / ".toolbelt" / "site"
    assert site.is_dir()
    imported = asyncio.run(
        bridge.exec(f"PYTHONPATH={site} python3 -c 'import shapely'", timeout_sec=60),
    )
    assert imported.exit_code == 0, imported.output


def _dist(name: str) -> str:
    return name.split("-", 1)[0]
