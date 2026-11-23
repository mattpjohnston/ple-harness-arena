import json
from pathlib import Path

import pytest

from ple_arena.suite.cli import main
from ple_arena.suite.scoreboard import ABLATION, REQUIRED
from ple_arena.suite.tasks import discover_tasks


def test_scoreboard_writes_means_and_token_sums(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    task_ids = [spec.id for spec in discover_tasks()]
    runs = [_write_run(tmp_path, name, task_ids) for name in REQUIRED]
    runs.append(_write_run(tmp_path, "later", task_ids, harness="later", score=0.1))
    md_path = tmp_path / "board.md"
    json_path = tmp_path / "board.json"
    code = main(["scoreboard", "--md", str(md_path), "--json", str(json_path), *map(str, runs)])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    text = md_path.read_text(encoding="utf-8")
    assert "| gen2_fusion | 1.000000 | 60 | 80 | gen2_fusion |" in text
    assert "| grok_hybrid | 0.000000 |" in text
    assert f"| {ABLATION} | 0.500000 |" in text
    assert "gen2_fusion mean_score 1.000000 is above grok_hybrid 0.000000." in text
    assert f"{ABLATION} mean_score 0.500000 is below gen2_fusion 1.000000." in text
    assert text.index("| naive |") < text.index("| gen2_fusion |")
    assert text.index(f"| {ABLATION} |") < text.index("| later |")
    for task_id in task_ids:
        assert task_id in text
    board = json.loads(json_path.read_text(encoding="utf-8"))
    assert board["model"] == "scripted"
    assert board["task_count"] == 20
    assert board["task_ids"] == task_ids
    fusion = next(row for row in board["rows"] if row["name"] == "gen2_fusion")
    assert fusion["mean_score"] == 1.0
    assert fusion["input_tokens"] == 60
    assert fusion["output_tokens"] == 80
    assert [task["id"] for task in fusion["tasks"]] == task_ids
    ablated = next(row for row in board["rows"] if row["name"] == ABLATION)
    assert ablated["harness"] == "gen2_fusion"
    assert ablated["off"] == "critic"
    assert "gen2_fusion mean_score=1.000000 input_tokens=60 output_tokens=80" in captured.out


def test_scoreboard_rejects_an_ablation_that_does_not_drop(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    task_ids = [spec.id for spec in discover_tasks()]
    runs = [_write_run(tmp_path, name, task_ids, score=1.0 if name != "grok_hybrid" else 0.0) for name in REQUIRED]
    md_path = tmp_path / "board.md"
    code = main(["scoreboard", "--md", str(md_path), "--json", str(tmp_path / "board.json"), *map(str, runs)])
    captured = capsys.readouterr()
    assert code == 1
    assert "not below gen2_fusion" in captured.err
    assert not md_path.exists()


def test_scoreboard_rejects_a_missing_harness(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    task_ids = [spec.id for spec in discover_tasks()]
    runs = [_write_run(tmp_path, name, task_ids) for name in REQUIRED if name != "diagnostics"]
    code = main(
        ["scoreboard", "--md", str(tmp_path / "board.md"), "--json", str(tmp_path / "board.json"), *map(str, runs)]
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "missing scoreboard row diagnostics" in captured.err


def test_scoreboard_rejects_a_gen2_off_that_does_not_match(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    task_ids = [spec.id for spec in discover_tasks()]
    runs = [_write_run(tmp_path, name, task_ids) for name in REQUIRED]
    payload_path = next(path for path in runs if path.name == f"w3-{ABLATION}-20.json")
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    payload["gen2_off"] = "model"
    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    code = main(
        ["scoreboard", "--md", str(tmp_path / "board.md"), "--json", str(tmp_path / "board.json"), *map(str, runs)]
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "gen2_off is model" in captured.err


def test_scoreboard_rejects_a_run_that_is_not_scripted(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    task_ids = [spec.id for spec in discover_tasks()]
    runs = [_write_run(tmp_path, name, task_ids) for name in REQUIRED]
    payload_path = next(path for path in runs if path.name == "w3-naive-20.json")
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    payload["model"] = "openai"
    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    code = main(
        ["scoreboard", "--md", str(tmp_path / "board.md"), "--json", str(tmp_path / "board.json"), *map(str, runs)]
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "model must be scripted" in captured.err


def _write_run(
    directory: Path,
    name: str,
    task_ids: list[str],
    *,
    harness: str | None = None,
    score: float | None = None,
) -> Path:
    if harness is None:
        harness = "gen2_fusion" if name == ABLATION else name
    if score is None:
        score = {"gen2_fusion": 1.0, "grok_hybrid": 0.0, ABLATION: 0.5}.get(name, 0.25)
    tokens_in = 3 if name == "gen2_fusion" else 2
    tokens_out = 4 if name == "gen2_fusion" else 1
    tasks = [
        {
            "id": task_id,
            "score": score,
            "hard_constraints_met": score == 1.0,
            "seconds": 0.1,
            "first_valid_deliverable_sec": 0.1,
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "error": None,
        }
        for task_id in task_ids
    ]
    mean = round(float(score), 6)
    payload = {
        "run_id": f"test-{name}",
        "harness": harness,
        "commit": "abc123",
        "model": "scripted",
        "tasks": tasks,
        "mean_score": mean,
    }
    path = directory / f"w3-{name}-20.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path
