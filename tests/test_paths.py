import asyncio
from pathlib import Path

from ple_arena.interface import TaskMessage
from ple_arena.lint_paths import findings_in_source, findings_in_tree
from ple_arena.paths import relative_to_workdir
from ple_arena.testing import LocalBridge

_HARDCODED_APP_STRIP = """
def normalize_path(path: str) -> str:
    text = path.strip().strip("`").strip()
    if text.startswith("/app/"):
        text = text[len("/app/") :]
    elif text.startswith("/"):
        text = text[1:]
    while text.startswith("./"):
        text = text[2:]
    return text
"""

_WORKDIR_STRIP = """
def normalize_path(path: str, workdir: str = "/app") -> str:
    text = path.strip().strip("`").strip()
    root = workdir.strip() or "/app"
    if not root.startswith("/"):
        root = f"/{root}"
    root = root.rstrip("/") or "/"
    if text == root:
        text = ""
    elif root != "/" and text.startswith(f"{root}/"):
        text = text[len(root) + 1 :]
    elif text.startswith("/"):
        text = text[1:]
    while text.startswith("./"):
        text = text[2:]
    return text
"""

_PARTS_TAIL = """
def _path(self, path: str) -> Path:
    p = Path(path)
    if p.is_absolute():
        p = p.relative_to(self.task.workdir) if p.is_relative_to(self.task.workdir) else Path(*p.parts[1:])
    resolved = (self.workdir / p).resolve()
    return resolved
"""


def test_a_non_app_workdir_strips_only_that_prefix() -> None:
    assert relative_to_workdir("/job/memo.md", "/job") == "memo.md"
    assert relative_to_workdir("/app/out/answer.md", "/app") == "out/answer.md"
    assert relative_to_workdir("out/answer.md", "/app") == "out/answer.md"


def test_an_absolute_path_outside_the_workdir_is_not_relocated() -> None:
    assert relative_to_workdir("/job/memo.md", "/app") is None
    assert relative_to_workdir("../../etc/passwd", "/app") is None
    assert relative_to_workdir("/app/../../x", "/app") is None


def test_bridge_writes_under_the_real_workdir(tmp_path: Path) -> None:
    task = TaskMessage(instruction="write the memo", workdir="/job")
    bridge = LocalBridge(tmp_path, task)
    assert asyncio.run(bridge.write_file("/job/memo.md", b"memo")) is True
    assert (tmp_path / "memo.md").read_bytes() == b"memo"
    assert not (tmp_path / "job" / "memo.md").exists()
    assert asyncio.run(bridge.write_file("/app/memo.md", b"no")) is False


def test_hardcoded_app_strip_fails_and_the_workdir_fix_passes() -> None:
    bad = findings_in_source(_HARDCODED_APP_STRIP, path="plan.py")
    assert len(bad) == 1
    assert "relative_to_workdir" in bad[0]
    assert findings_in_source(_WORKDIR_STRIP, path="plan.py") == []


def test_parts_tail_fallback_fails() -> None:
    bad = findings_in_source(_PARTS_TAIL, path="testing.py")
    assert len(bad) == 1
    assert "parts[1:]" in bad[0]


def test_the_repo_sources_pass() -> None:
    root = Path(__file__).parents[1]
    assert findings_in_tree(root) == []
