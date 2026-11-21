import asyncio
import json
import time
from pathlib import Path

import pytest

from ple_arena.interface import Bridge, Clock, ModelClient, ModelReply, Outcome, TaskMessage
from ple_arena.suite.cli import main
from ple_arena.suite.clock import ScaledClock
from ple_arena.suite.models import MODEL_ENV
from ple_arena.suite.runner import run_task
from ple_arena.suite.tasks import discover_tasks
from ple_arena.testing import ScriptedModel


class _Snoop:
    name = "snoop"

    def __init__(self) -> None:
        self.report = ""
        self.reads: dict[str, bytes | None] = {}
        self.listing = ""

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, model, clock
        probe = await bridge.exec(
            "if [ -e grader.py ] || [ -d reference ] || [ -e task.json ]; then echo leaked; else echo clean; fi"
        )
        self.report = probe.output.strip()
        for path in ("grader.py", "reference/design.json", "/app/grader.py", "/app/reference/design.json", "task.json"):
            self.reads[path] = await bridge.read_file(path)
        listed = await bridge.exec("find . -print")
        self.listing = listed.output
        return Outcome(final_message="snooped")


class _Sleeper:
    name = "sleeper"

    def __init__(self) -> None:
        self.wall = 0.0
        self.elapsed_sec = 0.0

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del task, bridge, model
        started = time.perf_counter()
        await clock.sleep(0.5)
        self.wall = time.perf_counter() - started
        self.elapsed_sec = clock.elapsed()
        return Outcome(final_message="slept")


def test_scaled_clock_runs_faster_than_the_wall() -> None:
    clock = ScaledClock(budget_sec=100, time_scale=20)
    started = time.perf_counter()
    asyncio.run(clock.sleep(0.5))
    wall = time.perf_counter() - started
    assert clock.elapsed() == pytest.approx(0.5, abs=0.15)
    assert clock.remaining() == pytest.approx(99.5, abs=0.15)
    assert wall < 0.2


def test_runner_hides_grader_and_reference_from_the_harness() -> None:
    spec = next(item for item in discover_tasks() if item.id == "shaft-optim-loop")
    assert (spec.root / "grader.py").is_file()
    assert (spec.root / "reference").is_dir()
    snoop = _Snoop()
    row = asyncio.run(run_task(spec, snoop, ScriptedModel([ModelReply(content="unused")]), time_scale=1))
    assert snoop.report == "clean"
    assert all(value is None for value in snoop.reads.values())
    listed = {line.strip().removeprefix("./") for line in snoop.listing.splitlines() if line.strip() not in {".", ""}}
    assert not any(path == "grader.py" or path.startswith("reference") or path == "task.json" for path in listed)
    assert row["score"] == 0


def test_gen2_off_is_recorded_on_the_run_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLE_ARENA_GEN2_OFF", "critic")
    out = tmp_path / "out.json"
    code = main(["run", "--harness", "naive", "--task", "pump-units", "--model", "scripted", "--out", str(out)])
    assert code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["gen2_off"] == "critic"
    assert payload["run_id"].endswith("-naive-scripted-off-critic")
    assert payload["model"] == "scripted"


def test_scripted_naive_run_writes_the_results_file(tmp_path: Path) -> None:
    out = tmp_path / "results.json"
    started = time.perf_counter()
    code = main(["run", "--harness", "naive", "--model", "scripted", "--time-scale", "1", "--out", str(out)])
    wall = time.perf_counter() - started
    assert code == 0
    assert wall < 45
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert set(payload) == {"run_id", "harness", "commit", "model", "tasks", "mean_score"}
    assert payload["harness"] == "naive"
    assert payload["model"] == "scripted"
    rows = payload["tasks"]
    assert len(rows) == 20
    scores = [row["score"] for row in rows]
    assert payload["mean_score"] == pytest.approx(sum(scores) / len(scores))
    by_id = {row["id"]: row for row in rows}
    text_tasks = {
        "shaft-optim-loop",
        "beam-hidden-deflection",
        "pump-units",
        "cantilever-mesh",
        "borehole-summary",
        "dispatch-no-pulp",
        "vessel-thickness",
        "mix-short-deadline",
        "mcp-boring-log",
        "catalogue-valve-schedule",
        "ifc-column-schema",
        "drawing-revision-b1",
        "trench-cost-bound",
        "pdf-rebar-schedule",
        "shapely-flood-clip",
        "clearance-false-pass",
        "pandas-peak-demand",
    }
    for task_id in text_tasks:
        assert by_id[task_id]["score"] >= 0.95
        assert by_id[task_id]["first_valid_deliverable_sec"] is not None
    assert 0 < by_id["package-early-stop"]["score"] < 0.95
    assert by_id["runoff-workbook"]["score"] == 0
    assert by_id["feeder-memo"]["score"] == 0
    assert by_id["runoff-workbook"]["first_valid_deliverable_sec"] is None
    fixture = json.loads(Path("suite/fixtures/pump-units.json").read_text(encoding="utf-8"))
    assert by_id["pump-units"]["input_tokens"] == fixture["input_tokens"]
    assert by_id["pump-units"]["output_tokens"] == fixture["output_tokens"]
    for row in rows:
        assert set(row) == {
            "id",
            "score",
            "hard_constraints_met",
            "seconds",
            "first_valid_deliverable_sec",
            "input_tokens",
            "output_tokens",
            "error",
        }
        assert 0 <= row["score"] <= 1
        assert row["error"] is None


def test_time_scale_flag_reaches_the_clock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sleeper = _Sleeper()
    monkeypatch.setattr("ple_arena.suite.cli.load_harness", lambda name: sleeper)
    code = main(
        [
            "run",
            "--harness",
            "naive",
            "--model",
            "scripted",
            "--task",
            "mix-short-deadline",
            "--time-scale",
            "20",
            "--out",
            str(tmp_path / "out.json"),
        ]
    )
    assert code == 0
    assert sleeper.wall < 0.2
    assert sleeper.elapsed_sec == pytest.approx(0.5, abs=0.15)


def test_time_scale_rejects_zero(tmp_path: Path) -> None:
    code = main(
        ["run", "--harness", "naive", "--model", "scripted", "--time-scale", "0", "--out", str(tmp_path / "out.json")]
    )
    assert code == 2
    assert not (tmp_path / "out.json").exists()


@pytest.mark.parametrize("missing", [*MODEL_ENV, None])
def test_openai_refuses_to_start_without_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], missing: str | None
) -> None:
    monkeypatch.setenv("MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("MODEL_API_KEY", "test-key-value")
    monkeypatch.setenv("MODEL_NAME", "local-script")
    if missing is None:
        for key in MODEL_ENV:
            monkeypatch.delenv(key)
    else:
        monkeypatch.delenv(missing)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("model client was constructed")

    monkeypatch.setattr("ple_arena.suite.runner.OpenAIChatModel", boom)
    monkeypatch.setattr("urllib.request.urlopen", boom)
    code = main(["run", "--harness", "naive", "--model", "openai", "--out", str(tmp_path / "out.json")])
    captured = capsys.readouterr()
    assert code == 2
    assert "test-key-value" not in captured.err
    assert "127.0.0.1" not in captured.err
    assert not (tmp_path / "out.json").exists()
    expected = MODEL_ENV if missing is None else (missing,)
    for key in expected:
        assert key in captured.err


def test_tasks_cover_four_disciplines() -> None:
    specs = discover_tasks()
    assert [spec.id for spec in specs] == sorted(spec.id for spec in specs)
    assert len(specs) == 20
    assert {spec.discipline for spec in specs} == {"structural", "civil", "electrical", "mechanical"}
    assert sum(spec.grading == "design" for spec in specs) == 2
    short = next(spec for spec in specs if spec.id == "mix-short-deadline")
    assert short.limits.agent_timeout_sec == 120
