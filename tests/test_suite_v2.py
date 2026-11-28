from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import shutil
import subprocess
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest

from ple_arena.interface import ModelClient
from ple_arena.suite.design_score import design_score
from ple_arena.suite.real_runner import (
    CLAUDE_COMMAND,
    DEFAULT_BASE_URL,
    DEFAULT_QWEN_MODEL,
    ClaudeCliModel,
    ConfigError,
    LocalQwenModel,
    endpoint_url,
    main,
)

SUITE = Path(__file__).resolve().parents[1] / "suite" / "tasks_v2"
TASK_IDS = sorted(path.name for path in SUITE.iterdir() if (path / "grader.py").is_file())
PAREN = re.compile(rb"\(([^)\\]*)\)")
SPOILER_WORDS = ("trap", "formula", "convert", "conversion", "hidden", "spoiler", "hard constraint")


def _load(task_id: str) -> Any:
    path = SUITE / task_id / "grader.py"
    spec = importlib.util.spec_from_file_location(f"suite_v2_{task_id.replace('-', '_')}", path)
    if spec is None or spec.loader is None:
        msg = f"cannot load {path}"
        raise ImportError(msg)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _workspace(task_id: str, tmp_path: Path) -> Path:
    return Path(shutil.copytree(SUITE / task_id / "workspace", tmp_path / "work"))


def test_sixteen_tasks_four_per_discipline() -> None:
    assert len(TASK_IDS) == 16
    counts: dict[str, int] = {}
    for task_id in TASK_IDS:
        payload = json.loads((SUITE / task_id / "task.json").read_text(encoding="utf-8"))
        assert payload["id"] == task_id
        assert payload["grading"] == "design"
        counts[payload["discipline"]] = counts.get(payload["discipline"], 0) + 1
    assert counts == {"civil": 4, "electrical": 4, "mechanical": 4, "structural": 4}


def test_workspaces_include_pdf_xlsx_ifc_csv_and_a_500kb_sse() -> None:
    pdfs = list(SUITE.glob("*/workspace/*.pdf"))
    assert pdfs
    assert all(path.read_bytes().startswith(b"%PDF") for path in pdfs)
    workbooks = list(SUITE.glob("*/workspace/*.xlsx"))
    assert workbooks
    for path in workbooks:
        assert zipfile.is_zipfile(path)
        with zipfile.ZipFile(path) as archive:
            assert "xl/worksheets/sheet1.xml" in archive.namelist()
    models = list(SUITE.glob("*/workspace/*.ifc"))
    assert models
    assert all(path.read_text(encoding="utf-8").startswith("ISO-10303-21") for path in models)
    assert list(SUITE.glob("*/workspace/*.csv"))
    catalogue = SUITE / "reducer-pick" / "workspace" / "catalogue.sse"
    assert catalogue.stat().st_size >= 500 * 1024
    head = catalogue.read_text(encoding="utf-8")[:80]
    assert head.startswith("event: message\ndata:")


@pytest.mark.parametrize("task_id", TASK_IDS)
def test_empty_draft_scores_zero(task_id: str, tmp_path: Path) -> None:
    result = _load(task_id).grade(_workspace(task_id, tmp_path))
    assert result.score == 0.0
    assert result.hard_constraints_met is False


@pytest.mark.parametrize("task_id", TASK_IDS)
def test_reference_scores_one(task_id: str, tmp_path: Path) -> None:
    work = _workspace(task_id, tmp_path)
    reference = (SUITE / task_id / "reference" / "design.json").read_text(encoding="utf-8")
    (work / "design.json").write_text(reference, encoding="utf-8")
    result = _load(task_id).grade(work)
    assert result.score == 1.0
    assert result.hard_constraints_met is True


@pytest.mark.parametrize("task_id", TASK_IDS)
def test_failed_hard_constraint_caps_the_score(task_id: str, tmp_path: Path) -> None:
    work = _workspace(task_id, tmp_path)
    failure = (SUITE / task_id / "fail" / "design.json").read_text(encoding="utf-8")
    (work / "design.json").write_text(failure, encoding="utf-8")
    result = _load(task_id).grade(work)
    assert result.hard_constraints_met is False
    assert result.score <= 0.4
    assert result.score == pytest.approx(0.3)


@pytest.mark.parametrize("task_id", TASK_IDS)
def test_prompts_do_not_state_the_spec_or_the_answer(task_id: str) -> None:
    task = json.loads((SUITE / task_id / "task.json").read_text(encoding="utf-8"))
    instruction = task["instruction"]
    lowered = instruction.lower()
    for word in SPOILER_WORDS:
        assert word not in lowered
    pdf = (SUITE / task_id / "workspace" / "spec.pdf").read_bytes()
    sentences = [match.decode("ascii") for match in PAREN.findall(pdf)]
    assert sentences
    for sentence in sentences:
        assert sentence not in instruction
    reference = json.loads((SUITE / task_id / "reference" / "design.json").read_text(encoding="utf-8"))
    for value in reference.values():
        if isinstance(value, str):
            assert value not in instruction


def test_no_hugging_face_payload() -> None:
    for path in SUITE.rglob("*"):
        if not path.is_file() or path.suffix not in {".py", ".json", ".csv", ".ifc", ".sse"}:
            continue
        text = path.read_text(encoding="utf-8").lower()
        assert "huggingface" not in text
        assert "google/physical-engineerings-last-exam" not in text


def test_pier_pad_reference_matches_the_kip_conversion() -> None:
    reference = json.loads((SUITE / "pier-pad-area" / "reference" / "design.json").read_text(encoding="utf-8"))
    demand_kn = 80 * 4.448
    assert reference["demand_kN"] == pytest.approx(demand_kn)
    assert reference["area_mm2"] == pytest.approx(demand_kn * 1000 / 8)
    assert reference["stress_mpa"] == pytest.approx(8)


def test_room_lux_reference_is_the_project_count() -> None:
    reference = json.loads((SUITE / "room-lux" / "reference" / "design.json").read_text(encoding="utf-8"))
    assert reference["area_m2"] == pytest.approx(300)
    assert reference["fixtures"] == pytest.approx(75)
    assert reference["lux"] == pytest.approx(500)


def test_design_score_caps_a_failed_hard_constraint_at_0_4() -> None:
    assert design_score(1.0, False, 1.0, 0.0) == pytest.approx(0.4)
    assert design_score(1.0, True, 1.0, 0.5) == pytest.approx(1.0)
    assert design_score(0.0, False, 0.0, 0.5) == pytest.approx(0.0)


def test_qwen_default_is_localhost_and_sends_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    seen: dict[str, object] = {}

    def post(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
        del timeout
        seen["url"] = url
        seen["headers"] = dict(headers)
        seen["payload"] = payload
        return {
            "choices": [
                {
                    "message": {
                        "content": "ok",
                        "tool_calls": [{"id": "1", "function": {"name": "look", "arguments": "{}"}}],
                    }
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "prompt_tokens_details": {"cached_tokens": 0}},
        }

    model = LocalQwenModel(post=post)
    assert isinstance(model, ModelClient)
    assert model.base_url == DEFAULT_BASE_URL
    assert "localhost" in DEFAULT_BASE_URL
    reply = asyncio.run(model.complete([{"role": "user", "content": "hi"}], tools=[{"type": "function"}]))
    assert reply.content == "ok"
    assert reply.model == DEFAULT_QWEN_MODEL
    assert reply.input_tokens == 3
    assert reply.tool_calls[0].name == "look"
    headers = seen["headers"]
    assert isinstance(headers, dict)
    assert "Authorization" not in headers
    assert "sk-test" not in json.dumps(seen)
    assert seen["url"] == "http://localhost:8000/v1/chat/completions"


def test_endpoint_rejects_credentials_and_file_urls() -> None:
    with pytest.raises(ConfigError):
        endpoint_url("http://user:secret@localhost:8000/v1")
    with pytest.raises(ConfigError):
        endpoint_url("file:///home/user/.claude/config.json")
    assert main(["--adapter", "qwen", "--base-url", "file:///tmp/keys"]) == 2


def test_dry_run_prints_auth_none(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--adapter", "qwen"]) == 0
    captured = capsys.readouterr()
    assert "localhost" in captured.out
    assert "auth=none" in captured.out


def test_claude_command_has_no_key_and_caps_concurrency(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen["argv"] = argv
        seen["input"] = kwargs.get("input")
        return subprocess.CompletedProcess(argv, 0, stdout="hello", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    reply = asyncio.run(ClaudeCliModel().complete([{"role": "user", "content": "ping"}]))
    assert reply.content == "hello"
    assert seen["argv"] == CLAUDE_COMMAND
    joined = " ".join(CLAUDE_COMMAND)
    assert "key" not in joined.lower()
    assert "sk-" not in joined

    lock = threading.Lock()
    current = 0
    peak = 0

    def run(_prompt: str) -> str:
        nonlocal current, peak
        with lock:
            current += 1
            peak = max(peak, current)
        time.sleep(0.05)
        with lock:
            current -= 1
        return "ok"

    async def go() -> None:
        jobs = [ClaudeCliModel(run=run).complete([{"role": "user", "content": str(i)}]) for i in range(4)]
        await asyncio.gather(*jobs)

    asyncio.run(go())
    assert peak == 2
