from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
from pathlib import Path

from ple_arena.harnesses.tree_search import HARNESS
from ple_arena.harnesses.tree_search.score import score_deliverables
from ple_arena.harnesses.tree_search.scripted_fixture import INSTRUCTION, RUN_ID, TASK_ID, replies, task_message
from ple_arena.harnesses.tree_search.spec import TaskSpec, draft_content, parse_task
from ple_arena.interface import ExecResult, Harness, ModelReply, Outcome
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel

ROOT = Path(__file__).resolve().parents[3]
RESULTS = ROOT / "results" / "w1-tree_search.json"

WINNER_MESSAGE = (
    "Kept branch candidate-2 checked out in /app. "
    "Store is git. "
    "Deliverables: report.md, calc.json. "
    "Scores: draft 0.25, candidate-1 0.50, candidate-2 1.00. "
    "Pruned: draft, candidate-1."
)


class NoGitBridge(LocalBridge):
    async def exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        stripped = command.strip()
        if stripped == "git --version" or stripped.startswith("git "):
            return ExecResult(exit_code=127, output="git: command not found")
        return await super().exec(command, timeout_sec)


def test_harness_protocol() -> None:
    assert isinstance(HARNESS, Harness)
    assert HARNESS.name == "tree_search"


def test_verifier_rejects_a_broken_equilibrium_and_an_over_limit_deflection() -> None:
    spec = parse_task(INSTRUCTION, "/app")
    weak_files = _reply_files(0)
    strong_files = _reply_files(1)
    weak = score_deliverables(spec, weak_files)
    strong = score_deliverables(spec, strong_files)
    weak_passed = {check.name: check.passed for check in weak.checks}
    assert weak.value == 0.5
    assert weak_passed == {
        "file validity": True,
        "units": True,
        "equilibrium": False,
        "code limits": False,
    }
    assert strong.value == 1.0
    assert strong.hard_constraints_met


def test_scripted_run_writes_deliverables_and_reports_usage(tmp_path: Path) -> None:
    outcome, bridge, model = asyncio.run(_run(tmp_path))
    assert outcome.error is None
    assert outcome.final_message == WINNER_MESSAGE
    assert (tmp_path / "report.md").read_text().startswith("# Beam option B")
    calc = json.loads((tmp_path / "calc.json").read_text())
    deflection = next(item for item in calc["quantities"] if item["name"] == "deflection")
    assert deflection["value"] == 12
    assert len(bridge.usage_records) == len(model.calls) == 2
    expected = tuple(
        (reply.model, reply.input_tokens, reply.output_tokens, reply.cache_read_tokens) for reply in replies()
    )
    assert tuple(bridge.usage_records) == expected


def test_keeps_the_higher_scoring_branch_and_prunes_the_lower_one(tmp_path: Path) -> None:
    outcome, _bridge, _model = asyncio.run(_run(tmp_path))
    assert outcome.final_message == WINNER_MESSAGE
    assert _git(tmp_path, "branch", "--show-current") == "candidate-2"
    branches = _git(tmp_path, "branch")
    assert "candidate-2" in branches
    assert "candidate-1" not in branches
    assert "draft" not in branches
    reflog = _git(tmp_path, "reflog")
    assert "candidate-1" in reflog
    assert "candidate-2" in reflog
    assert "option A" not in (tmp_path / "report.md").read_text()
    assert "option B" in (tmp_path / "report.md").read_text()


def test_directory_snapshots_when_git_version_fails(tmp_path: Path) -> None:
    task = task_message()
    bridge = NoGitBridge(tmp_path, task)
    outcome, _bridge, model = asyncio.run(_run(tmp_path, bridge))
    assert outcome.error is None
    assert outcome.final_message == WINNER_MESSAGE.replace("Store is git.", "Store is directory snapshots.")
    assert not (tmp_path / ".git").exists()
    assert (
        (tmp_path / ".tree_search" / "snapshots" / "candidate-2" / "report.md")
        .read_text()
        .startswith("# Beam option B")
    )
    assert not (tmp_path / ".tree_search" / "snapshots" / "candidate-1").exists()
    assert not (tmp_path / ".tree_search" / "snapshots" / "draft").exists()
    assert (tmp_path / "report.md").read_text().startswith("# Beam option B")
    assert len(bridge.usage_records) == len(model.calls) == 2


def test_unparsed_replies_keep_the_draft_and_still_report_usage(tmp_path: Path) -> None:
    task = task_message()
    bridge = LocalBridge(tmp_path, task)
    clock = FakeClock(budget_sec=21600)
    model = ScriptedModel(
        (
            ModelReply(content="no files here", input_tokens=3, output_tokens=4, model="scripted"),
            ModelReply(content="still no json", input_tokens=5, output_tokens=6, model="scripted"),
        )
    )
    outcome = asyncio.run(HARNESS.run(task, bridge, model, clock))
    assert outcome.error is None
    assert outcome.final_message == (
        "Kept branch draft checked out in /app. "
        "Store is git. "
        "Deliverables: report.md, calc.json. "
        "Scores: draft 0.25, candidate-1 0.25, candidate-2 0.25. "
        "Pruned: candidate-1, candidate-2."
    )
    assert json.loads((tmp_path / "calc.json").read_text()) == {"status": "draft"}
    assert len(bridge.usage_records) == len(model.calls) == 2


def test_short_clock_still_writes_a_complete_draft(tmp_path: Path) -> None:
    task = task_message()
    bridge = LocalBridge(tmp_path, task)
    clock = FakeClock(budget_sec=30)
    model = ScriptedModel(())
    outcome = asyncio.run(HARNESS.run(task, bridge, model, clock))
    assert outcome.error is None
    assert outcome.final_message == (
        "Kept branch draft checked out in /app. "
        "Store is git. "
        "Deliverables: report.md, calc.json. "
        "Scores: draft 0.25. "
        "Pruned: none."
    )
    assert json.loads((tmp_path / "calc.json").read_text()) == {"status": "draft"}
    assert (tmp_path / "report.md").read_text().startswith("# Draft")
    assert bridge.usage_records == []
    assert model.calls == []
    assert _git(tmp_path, "branch", "--show-current") == "draft"


def test_file_validity_rejects_an_ifc_without_the_step_header() -> None:
    spec = parse_task("Deliverables:\n- model.ifc\n- note.pdf\n", "/app")
    files = {"model.ifc": draft_content("model.ifc"), "note.pdf": draft_content("note.pdf")}
    assert _check(files, spec, "file validity") is True
    files["model.ifc"] = b"not an ifc file"
    assert _check(files, spec, "file validity") is False


def test_deliverable_section_strips_the_workdir_prefix() -> None:
    spec = parse_task("Deliverables:\n- /app/out/report.md\n", "/app")
    assert spec.deliverables == ("out/report.md",)


def test_results_file_matches_a_fresh_scripted_run(tmp_path: Path) -> None:
    on_disk = json.loads(RESULTS.read_text())
    fresh = build_result(tmp_path, commit=on_disk["commit"])
    assert on_disk == fresh
    assert on_disk["model"] == "scripted"
    assert on_disk["harness"] == "tree_search"
    assert on_disk["run_id"] == RUN_ID
    assert on_disk["tasks"][0]["id"] == TASK_ID
    assert on_disk["tasks"][0]["score"] == 1.0
    assert on_disk["tasks"][0]["hard_constraints_met"] is True
    assert on_disk["mean_score"] == 1.0
    assert len(on_disk["commit"]) == 40


def build_result(workdir: Path, commit: str) -> dict[str, object]:
    outcome, bridge, clock = asyncio.run(_run_clocked(workdir))
    spec = parse_task(INSTRUCTION, "/app")
    files = {path: (workdir / path).read_bytes() for path in spec.deliverables}
    scored = score_deliverables(spec, files)
    task_row = {
        "id": TASK_ID,
        "score": scored.value,
        "hard_constraints_met": scored.hard_constraints_met,
        "seconds": clock.elapsed(),
        "first_valid_deliverable_sec": _first_valid(bridge.logs),
        "input_tokens": sum(record[1] for record in bridge.usage_records),
        "output_tokens": sum(record[2] for record in bridge.usage_records),
        "error": outcome.error,
    }
    return {
        "run_id": RUN_ID,
        "harness": HARNESS.name,
        "commit": commit,
        "model": "scripted",
        "tasks": [task_row],
        "mean_score": scored.value,
    }


def write_results(commit: str) -> None:
    with tempfile.TemporaryDirectory() as raw:
        document = build_result(Path(raw), commit=commit)
    RESULTS.write_text(json.dumps(document, indent=2) + "\n")


async def _run(workdir: Path, bridge: LocalBridge | None = None) -> tuple[Outcome, LocalBridge, ScriptedModel]:
    outcome, used, _clock, model = await _run_parts(workdir, bridge, replies())
    return outcome, used, model


async def _run_clocked(workdir: Path) -> tuple[Outcome, LocalBridge, FakeClock]:
    outcome, bridge, clock, _model = await _run_parts(workdir, None, replies())
    return outcome, bridge, clock


async def _run_parts(
    workdir: Path,
    bridge: LocalBridge | None,
    scripted: tuple[ModelReply, ...],
) -> tuple[Outcome, LocalBridge, FakeClock, ScriptedModel]:
    task = task_message()
    used = bridge if bridge is not None else LocalBridge(workdir, task)
    clock = FakeClock(budget_sec=21600)
    model = ScriptedModel(scripted)
    outcome = await HARNESS.run(task, used, model, clock)
    return outcome, used, clock, model


def _check(files: dict[str, bytes], spec: TaskSpec, name: str) -> bool:
    return next(check.passed for check in score_deliverables(spec, files).checks if check.name == name)


def _reply_files(index: int) -> dict[str, bytes]:
    content = replies()[index].content or ""
    files = json.loads(content)["files"]
    return {path: text.encode() for path, text in files.items()}


def _first_valid(logs: list[str]) -> float:
    prefix = "first_valid_deliverable_sec "
    for line in logs:
        if line.startswith(prefix):
            return float(line.removeprefix(prefix))
    return 0.0


def _git(workdir: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=workdir,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


if __name__ == "__main__":
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    write_results(sha)
