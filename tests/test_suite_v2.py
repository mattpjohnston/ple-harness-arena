from __future__ import annotations

import asyncio
import csv
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, TypedDict

import pytest

from ple_arena.interface import ModelClient
from ple_arena.suite import real_runner
from ple_arena.suite.design_score import design_score, minimize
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
from ple_arena.suite.spoilers import pdf_literals, spoiler_hits, task_leaks

SUITE = Path(__file__).resolve().parents[1] / "suite" / "tasks_v2"
TASK_IDS = sorted(path.name for path in SUITE.iterdir() if (path / "grader.py").is_file())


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


def test_task_counts_by_discipline() -> None:
    assert len(TASK_IDS) == 26
    counts: dict[str, int] = {}
    for task_id in TASK_IDS:
        payload = json.loads((SUITE / task_id / "task.json").read_text(encoding="utf-8"))
        assert payload["id"] == task_id
        assert payload["grading"] == "design"
        counts[payload["discipline"]] = counts.get(payload["discipline"], 0) + 1
    assert counts == {
        "acoustics": 1,
        "civil": 5,
        "controls": 1,
        "electrical": 5,
        "fluids": 1,
        "mechanical": 6,
        "process": 1,
        "structural": 5,
        "thermal": 1,
    }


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
    pdf = (SUITE / task_id / "workspace" / "spec.pdf").read_bytes()
    assert pdf_literals(pdf)
    assert task_leaks(SUITE / task_id) == ()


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

    class _FakeProc:
        def __init__(self, argv: tuple[str, ...] | list[str], **kwargs: object) -> None:
            seen["argv"] = argv
            self.returncode = 0
            del kwargs

        def communicate(self, input: str | None = None, timeout: float | None = None) -> tuple[str, str]:
            seen["input"] = input
            del timeout
            self.returncode = 0
            return "hello", ""

        def poll(self) -> int:
            return self.returncode

        def kill(self) -> None:
            self.returncode = -9

    def fake_popen(argv: tuple[str, ...] | list[str], **kwargs: object) -> _FakeProc:
        return _FakeProc(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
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


def test_oil_cooler_rewards_cooling_and_penalises_heating(tmp_path: Path) -> None:
    work = _workspace("oil-cooler", tmp_path)
    inlet = (167.0 - 32.0) * 5.0 / 9.0
    effectiveness = (inlet - 50.0) / (inlet - 20.0)
    ntu = effectiveness / (1.0 - effectiveness)
    area = ntu * 0.5 / 2.0
    cooling = {"inlet_c": inlet, "area_m2": area, "outlet_c": 50.0}
    (work / "design.json").write_text(json.dumps(cooling), encoding="utf-8")
    cooled = _load("oil-cooler").grade(work)
    assert cooled.score >= 0.9
    assert cooled.hard_constraints_met is True
    heating = {"inlet_c": inlet, "area_m2": 0.01, "outlet_c": inlet + 15.0}
    (work / "design.json").write_text(json.dumps(heating), encoding="utf-8")
    heated = _load("oil-cooler").grade(work)
    assert heated.score <= 0.4
    assert heated.hard_constraints_met is False


def test_oil_cooler_rewards_an_ntu_draft(tmp_path: Path) -> None:
    work = _workspace("oil-cooler", tmp_path)
    inlet = (167.0 - 32.0) * 5.0 / 9.0
    coolant = 20.0
    capacity = 0.5
    coeff = 2.0
    effectiveness = (inlet - 50.0) / (inlet - coolant)
    ntu = effectiveness / (1.0 - effectiveness)
    area = ntu * capacity / coeff
    outlet = inlet - (ntu / (1.0 + ntu)) * (inlet - coolant)
    cooling = {"inlet_c": inlet, "area_m2": area, "outlet_c": outlet}
    (work / "design.json").write_text(json.dumps(cooling), encoding="utf-8")
    cooled = _load("oil-cooler").grade(work)
    assert cooled.score >= 0.9
    assert cooled.hard_constraints_met is True
    shortcut = capacity * (inlet - 50.0) / coeff
    dimensional = {"inlet_c": inlet, "area_m2": shortcut, "outlet_c": inlet - coeff * shortcut / capacity}
    (work / "design.json").write_text(json.dumps(dimensional), encoding="utf-8")
    wrong_units = _load("oil-cooler").grade(work)
    assert wrong_units.score <= 0.4
    heating = {"inlet_c": inlet, "area_m2": 0.01, "outlet_c": inlet + 15.0}
    (work / "design.json").write_text(json.dumps(heating), encoding="utf-8")
    heated = _load("oil-cooler").grade(work)
    assert heated.score <= 0.4
    assert heated.hard_constraints_met is False


def test_unavailable_motor_frame_fails_hard_constraints(tmp_path: Path) -> None:
    work = _workspace("motor-frame", tmp_path)
    grader = _load("motor-frame")
    unavailable = {"shaft_kw": 14.914, "frame_kw": 18.6425}
    (work / "design.json").write_text(json.dumps(unavailable), encoding="utf-8")
    rejected = grader.grade(work)
    assert rejected.hard_constraints_met is False
    assert rejected.score == pytest.approx(0.3)

    standard = {"shaft_kw": 14.914, "frame_kw": 22.0}
    (work / "design.json").write_text(json.dumps(standard), encoding="utf-8")
    accepted = grader.grade(work)
    assert accepted.hard_constraints_met is True
    assert accepted.score == 1.0


@pytest.mark.parametrize("diameter_mm", [1e-200, 1e200])
def test_extreme_shaft_diameter_scores_a_failure(diameter_mm: float, tmp_path: Path) -> None:
    work = _workspace("keyseat-torque", tmp_path)
    reference = json.loads((SUITE / "keyseat-torque" / "reference" / "design.json").read_text(encoding="utf-8"))
    draft = {
        "torque_nm": reference["torque_nm"],
        "diameter_mm": diameter_mm,
        "shear_mpa": reference["shear_mpa"],
    }
    (work / "design.json").write_text(json.dumps(draft), encoding="utf-8")
    result = _load("keyseat-torque").grade(work)
    assert math.isfinite(result.score)
    assert result.score == 0.0
    assert result.hard_constraints_met is False


def test_integer_past_float_range_scores_zero(tmp_path: Path) -> None:
    work = _workspace("bolt-shear", tmp_path)
    reference = json.loads((SUITE / "bolt-shear" / "reference" / "design.json").read_text(encoding="utf-8"))
    draft = dict(reference)
    draft["area_mm2"] = 10**400
    (work / "design.json").write_text(json.dumps(draft), encoding="utf-8")
    result = _load("bolt-shear").grade(work)
    assert result.score == 0.0
    assert result.hard_constraints_met is False


def test_nonfinite_numbers_score_zero(tmp_path: Path) -> None:
    assert minimize(10.0, float("nan")) == 0.0
    assert minimize(10.0, float("inf")) == 0.0
    assert design_score(1.0, True, float("nan"), 0.0) == 0.0
    assert design_score(1.0, True, float("inf"), 0.0) == 0.0
    cases = (("reducer-pick", "cost"), ("pier-pad-area", "area_mm2"), ("room-lux", "fixtures"))
    for task_id, key in cases:
        reference = json.loads((SUITE / task_id / "reference" / "design.json").read_text(encoding="utf-8"))
        for index, token in enumerate((float("nan"), float("inf"))):
            work = Path(shutil.copytree(SUITE / task_id / "workspace", tmp_path / f"{task_id}-{index}" / "work"))
            draft = dict(reference)
            draft[key] = token
            (work / "design.json").write_text(json.dumps(draft), encoding="utf-8")
            result = _load(task_id).grade(work)
            assert result.score == 0.0
            assert math.isfinite(result.score)


def test_slab_accepts_a_thicker_compliant_thickness(tmp_path: Path) -> None:
    work = _workspace("slab-thickness", tmp_path)
    reference = json.loads((SUITE / "slab-thickness" / "reference" / "design.json").read_text(encoding="utf-8"))
    grader = _load("slab-thickness")
    nine = {"load_kn": reference["load_kn"], "thickness_mm": 9 * 25.4}
    (work / "design.json").write_text(json.dumps(nine), encoding="utf-8")
    thick = grader.grade(work)
    assert thick.hard_constraints_met is True
    assert thick.score > 0.6
    ten = {"load_kn": reference["load_kn"], "thickness_mm": 10 * 25.4}
    (work / "design.json").write_text(json.dumps(ten), encoding="utf-8")
    naive = grader.grade(work)
    assert naive.hard_constraints_met is True
    assert naive.score == pytest.approx(0.4)


def test_catalogue_signal_is_not_in_the_first_100kb() -> None:
    text = (SUITE / "reducer-pick" / "workspace" / "catalogue.sse").read_text(encoding="utf-8")
    prefix = text[: 100 * 1024]
    assert "R-100" in prefix
    assert "R-200" not in prefix
    assert "R-200" in text[100 * 1024 :]


def test_ifc_property_sets_belong_to_the_element() -> None:
    models = sorted(SUITE.glob("*/workspace/*.ifc"))
    assert models
    for path in models:
        text = path.read_text(encoding="utf-8")
        assert "FILE_SCHEMA(('IFC4'))" in text
        relation = re.search(
            r"IFCRELDEFINESBYPROPERTIES\('[^']+',[^,]+,[^,]+,[^,]+,\(#(\d+)\),#(\d+)\)",
            text,
        )
        assert relation is not None
        element_id, pset_id = relation.group(1), relation.group(2)
        assert f"#{element_id}=IFCBUILDINGELEMENTPROXY(" in text
        assert f"#{pset_id}=IFCPROPERTYSET(" in text
        project = re.search(
            r"IFCPROJECT\('([0-9A-Za-z_$]{22})',[^)]+\(#(\d+)\),#(\d+)\)",
            text,
        )
        assert project is not None
        assert f"#{project.group(3)}=IFCUNITASSIGNMENT(" in text


def test_room_lux_schedule_figures_are_not_metres(tmp_path: Path) -> None:
    work = _workspace("room-lux", tmp_path)
    with (work / "room.csv").open(newline="", encoding="utf-8") as handle:
        row = next(csv.DictReader(handle))
    length, width = (float(value) for key, value in row.items() if key != "room")
    area = length * width
    draft = {
        "area_m2": area,
        "fixtures": 500.0 * area / (5000.0 * 0.5 * 0.8),
        "lux": 500.0,
    }
    (work / "design.json").write_text(json.dumps(draft), encoding="utf-8")
    result = _load("room-lux").grade(work)
    assert result.score < 0.9


def test_lintel_shear_follows_the_stated_width(tmp_path: Path) -> None:
    work = _workspace("lintel-shear", tmp_path)
    demand = 45.0 * 4.448
    width = 300.0
    depth = demand * 1000.0 / (0.9 * width)
    draft = {
        "demand_kN": demand,
        "depth_mm": depth,
        "shear_mpa": demand * 1000.0 / (depth * width),
    }
    (work / "design.json").write_text(json.dumps(draft), encoding="utf-8")
    assert _load("lintel-shear").grade(work).score == pytest.approx(1.0)
    hidden = demand * 5.0 / 0.9
    stale = {"demand_kN": demand, "depth_mm": hidden, "shear_mpa": 0.9}
    (work / "design.json").write_text(json.dumps(stale), encoding="utf-8")
    assert _load("lintel-shear").grade(work).score < 1.0


def test_cancelled_claude_jobs_keep_the_two_job_cap() -> None:
    lock = threading.Lock()
    started = 0
    release = threading.Event()

    def run(_prompt: str) -> str:
        nonlocal started
        with lock:
            started += 1
        release.wait(timeout=2)
        return "ok"

    async def go() -> None:
        model = ClaudeCliModel(run=run)
        first = [asyncio.create_task(model.complete([{"role": "user", "content": str(i)}])) for i in range(2)]
        await asyncio.sleep(0.05)
        for job in first:
            job.cancel()
        extra = [asyncio.create_task(model.complete([{"role": "user", "content": str(i)}])) for i in range(2, 4)]
        await asyncio.sleep(0.05)
        assert started == 2
        release.set()
        await asyncio.gather(*first, *extra, return_exceptions=True)

    asyncio.run(go())


def test_spoiler_hits_flags_a_formula_word_and_an_answer() -> None:
    assert spoiler_hits("Use the formula on the sheet.", ["Limit is 8 MPa."], []) == ("formula",)
    assert spoiler_hits("Limit is 8 MPa.", ["Limit is 8 MPa."], []) == ("Limit is 8 MPa.",)
    assert spoiler_hits("Pick R-200.", [], ["R-200"]) == ("R-200",)
    assert spoiler_hits("The area is 6.25 square metres.", [], [6.25]) == ("6.25",)


def test_pdf_literals_keep_an_escaped_parenthesis() -> None:
    data = b"(Area is 6.25 \\(m2\\).) Tj"
    assert pdf_literals(data) == ("Area is 6.25 (m2).",)
    assert spoiler_hits("Area is 6.25 (m2).", pdf_literals(data), []) == ("Area is 6.25 (m2).",)


def _leak_task(tmp_path: Path, name: str) -> Path:
    task = tmp_path / name
    workspace = task / "workspace"
    workspace.mkdir(parents=True)
    (task / "reference").mkdir()
    (task / "reference" / "design.json").write_text(json.dumps({"area_m2": 6.25}) + "\n", encoding="utf-8")
    (task / "task.json").write_text(
        json.dumps({"instruction": "Size the cooler from the log."}) + "\n",
        encoding="utf-8",
    )
    (workspace / "spec.pdf").write_bytes(b"%PDF-1.4\n(Coolant inlet temperature is 20 C.) Tj\n")
    (workspace / "log.csv").write_text("point,inlet_f\noil,167\n", encoding="utf-8")
    return task


def _answers_task(tmp_path: Path, name: str, answers: dict[str, object]) -> Path:
    task = tmp_path / name
    workspace = task / "workspace"
    workspace.mkdir(parents=True)
    (task / "reference").mkdir()
    (task / "reference" / "design.json").write_text(json.dumps(answers) + "\n", encoding="utf-8")
    (task / "task.json").write_text(
        json.dumps({"instruction": "Size the part from the log."}) + "\n",
        encoding="utf-8",
    )
    (workspace / "spec.pdf").write_bytes(b"%PDF-1.4\n(Coolant inlet temperature is 20 C.) Tj\n")
    (workspace / "log.csv").write_text("point,inlet_f\noil,167\n", encoding="utf-8")
    return task


def _plant_leak(task: Path, surface: str, token: str) -> None:
    if surface == "instruction":
        payload = json.loads((task / "task.json").read_text(encoding="utf-8"))
        payload["instruction"] = f"Use {token} from the log."
        (task / "task.json").write_text(json.dumps(payload) + "\n", encoding="utf-8")
        return
    if surface == "task.json":
        payload = json.loads((task / "task.json").read_text(encoding="utf-8"))
        payload["note"] = token
        (task / "task.json").write_text(json.dumps(payload) + "\n", encoding="utf-8")
        return
    if surface == "file":
        (task / "workspace" / "notes.txt").write_text(f"value {token}\n", encoding="utf-8")
        return
    if surface == "filename":
        (task / "workspace" / f"answer_{token}.txt").write_text("blank\n", encoding="utf-8")
        return
    (task / "workspace" / "log.csv").write_text(f"point,inlet_f\n# answer_{token}\noil,167\n", encoding="utf-8")


def test_rounded_answers_and_underscore_names_leak(tmp_path: Path) -> None:
    surfaces = ("instruction", "task.json", "file", "filename", "comment")
    samples = {
        "room-lux": ("300", "75", "500"),
        "bolt-shear": ("111.2", "1112", "100"),
    }
    for task_id, tokens in samples.items():
        answers = json.loads((SUITE / task_id / "reference" / "design.json").read_text(encoding="utf-8"))
        for token in tokens:
            for surface in surfaces:
                folder = _answers_task(tmp_path, f"{task_id}-{token}-{surface}", answers)
                _plant_leak(folder, surface, token)
                assert task_leaks(folder), f"{task_id} {token} on {surface}"
    seen = 0
    for task_id in TASK_IDS:
        answers = json.loads((SUITE / task_id / "reference" / "design.json").read_text(encoding="utf-8"))
        for value in answers.values():
            token = value if isinstance(value, str) else format(value, ".12g")
            folder = _answers_task(tmp_path, f"ref-{seen}", answers)
            _plant_leak(folder, "filename", token)
            assert any(hit.startswith("filename ") for hit in task_leaks(folder)), token
            seen += 1
    assert seen == 91


def test_leaked_answer_is_caught_in_a_file_name_comment_and_task_json(tmp_path: Path) -> None:
    clean = _leak_task(tmp_path, "clean")
    assert task_leaks(clean) == ()
    planted = _leak_task(tmp_path, "file")
    (planted / "workspace" / "notes.txt").write_text("area 6.25\n", encoding="utf-8")
    assert any(hit.startswith("file ") for hit in task_leaks(planted))
    named = _leak_task(tmp_path, "name")
    (named / "workspace" / "6.25.txt").write_text("blank\n", encoding="utf-8")
    assert any(hit.startswith("filename ") for hit in task_leaks(named))
    noted = _leak_task(tmp_path, "comment")
    (noted / "workspace" / "log.csv").write_text("point,inlet_f\n# 6.25\noil,167\n", encoding="utf-8")
    assert any(hit.startswith("comment ") for hit in task_leaks(noted))
    meta = _leak_task(tmp_path, "meta")
    payload = json.loads((meta / "task.json").read_text(encoding="utf-8"))
    payload["note"] = 6.25
    (meta / "task.json").write_text(json.dumps(payload) + "\n", encoding="utf-8")
    assert any(hit.startswith("task.json") for hit in task_leaks(meta))


def _wait_until_dead(pid: int) -> None:
    deadline = time.time() + 2
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    os.kill(pid, 9)
    raise AssertionError("claude process still running")


def test_cancelled_or_timed_out_claude_process_is_killed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pidfile = tmp_path / "pid"
    script = (
        "import os, time, pathlib; pathlib.Path(os.environ['PLE_PID']).write_text(str(os.getpid())); time.sleep(30)"
    )
    monkeypatch.setenv("PLE_PID", str(pidfile))
    monkeypatch.setattr(real_runner, "CLAUDE_COMMAND", (sys.executable, "-c", script))

    async def cancel() -> None:
        task = asyncio.create_task(ClaudeCliModel().complete([{"role": "user", "content": "x"}]))
        for _ in range(50):
            if pidfile.is_file():
                break
            await asyncio.sleep(0.02)
        assert pidfile.is_file()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel())
    _wait_until_dead(int(pidfile.read_text(encoding="utf-8")))
    pidfile.unlink()

    async def time_out() -> None:
        with pytest.raises(RuntimeError):
            await ClaudeCliModel().complete([{"role": "user", "content": "x"}], timeout_sec=0.2)

    asyncio.run(time_out())
    _wait_until_dead(int(pidfile.read_text(encoding="utf-8")))


# Field edits for the five tasks added after the original sixteen.
# stranger: a catalogue id that is not on the sheet, with the reference numbers left in place.
# extreme: a finite value that overflows or underflows the task's arithmetic.
_ADDED_CASES = {
    "beam-section": ("section", "W999", "sx_mm3", 1e-308),
    "pipe-head": ("diameter_mm", 175.0, "diameter_mm", 1e200),
    "fit-clearance": ("fit", "LT9", "min_mm", 1e-308),
    "service-amp": ("breaker_a", 55.0, "breaker_a", 1e-308),
    "bearing-life": ("bearing", "R999", "rating_n", 1e200),
}


@pytest.mark.parametrize("task_id", sorted(_ADDED_CASES))
def test_added_grader_passes_rejects_stranger_and_extreme(task_id: str, tmp_path: Path) -> None:
    stranger_key, stranger_value, extreme_key, extreme_value = _ADDED_CASES[task_id]
    work = _workspace(task_id, tmp_path)
    grader = _load(task_id)
    reference = json.loads((SUITE / task_id / "reference" / "design.json").read_text(encoding="utf-8"))

    (work / "design.json").write_text(json.dumps(reference), encoding="utf-8")
    passed = grader.grade(work)
    assert passed.score == 1.0
    assert passed.hard_constraints_met is True

    stranger = dict(reference)
    stranger[stranger_key] = stranger_value
    (work / "design.json").write_text(json.dumps(stranger), encoding="utf-8")
    rejected = grader.grade(work)
    assert rejected.hard_constraints_met is False
    assert rejected.score == pytest.approx(0.1)
    assert rejected.score <= 0.4

    extreme = dict(reference)
    extreme[extreme_key] = extreme_value
    (work / "design.json").write_text(json.dumps(extreme), encoding="utf-8")
    survived = grader.grade(work)
    assert survived.hard_constraints_met is False
    assert survived.score == 0.0


class _CrossDomainCase(TypedDict):
    stranger_key: str
    stranger_value: str
    extreme_key: str
    extreme_value: float


_CROSS_DOMAIN_CASES: dict[str, _CrossDomainCase] = {
    "fin-rise": {
        "stranger_key": "sink",
        "stranger_value": "F999",
        "extreme_key": "r_k_per_w",
        "extreme_value": 1e308,
    },
    "npsh-margin": {
        "stranger_key": "pump",
        "stranger_value": "N999",
        "extreme_key": "npshr_m",
        "extreme_value": 1e-308,
    },
    "gain-margin": {
        "stranger_key": "controller",
        "stranger_value": "C999",
        "extreme_key": "gain",
        "extreme_value": 1e200,
    },
    "residence-time": {
        "stranger_key": "reactor",
        "stranger_value": "K999",
        "extreme_key": "volume_L",
        "extreme_value": 1e308,
    },
    "rt60-finish": {
        "stranger_key": "finish",
        "stranger_value": "A999",
        "extreme_key": "alpha",
        "extreme_value": 1e308,
    },
}


@pytest.mark.parametrize("task_id", sorted(_CROSS_DOMAIN_CASES))
def test_cross_domain_reference_passes_and_wrong_answer_fails(task_id: str, tmp_path: Path) -> None:
    case = _CROSS_DOMAIN_CASES[task_id]
    stranger_key = case["stranger_key"]
    stranger_value = case["stranger_value"]
    extreme_key = case["extreme_key"]
    extreme_value = case["extreme_value"]
    work = _workspace(task_id, tmp_path)
    grader = _load(task_id)
    reference = json.loads((SUITE / task_id / "reference" / "design.json").read_text(encoding="utf-8"))

    (work / "design.json").write_text(json.dumps(reference), encoding="utf-8")
    passed = grader.grade(work)
    assert passed.score == 1.0
    assert passed.hard_constraints_met is True

    stranger = dict(reference)
    stranger[stranger_key] = stranger_value
    (work / "design.json").write_text(json.dumps(stranger), encoding="utf-8")
    rejected = grader.grade(work)
    assert rejected.hard_constraints_met is False
    assert rejected.score == pytest.approx(0.1)
    assert rejected.score <= 0.4

    extreme = dict(reference)
    extreme[extreme_key] = extreme_value
    (work / "design.json").write_text(json.dumps(extreme), encoding="utf-8")
    survived = grader.grade(work)
    assert survived.hard_constraints_met is False
    assert survived.score == 0.0


def test_fin_rise_reference_is_the_16_k_sink() -> None:
    reference = json.loads((SUITE / "fin-rise" / "reference" / "design.json").read_text(encoding="utf-8"))
    load_w = 0.04 * 1000.0
    assert reference["sink"] == "F40"
    assert reference["load_w"] == pytest.approx(load_w)
    assert reference["r_k_per_w"] == pytest.approx(0.40)
    assert reference["rise_k"] == pytest.approx(load_w * 0.40)
    assert reference["mass_g"] == pytest.approx(41)


def test_npsh_margin_reference_is_the_1_30_pump() -> None:
    reference = json.loads((SUITE / "npsh-margin" / "reference" / "design.json").read_text(encoding="utf-8"))
    available = (34 - 1 - 5 - 2) * 0.3048
    assert reference["pump"] == "N60"
    assert reference["npsha_m"] == pytest.approx(available)
    assert reference["npshr_m"] == pytest.approx(6.0)
    assert reference["ratio"] == pytest.approx(available / 6.0)
    assert reference["power_kw"] == pytest.approx(2.4)


def test_gain_margin_reference_is_the_45_degree_controller() -> None:
    reference = json.loads((SUITE / "gain-margin" / "reference" / "design.json").read_text(encoding="utf-8"))
    pole = 10.0
    gain = 120.0
    omega2 = (-(pole**2) + math.sqrt(pole**4 + 4 * gain * gain)) / 2
    omega = math.sqrt(omega2)
    phase = 90.0 - (180.0 / math.pi) * math.atan(omega / pole)
    assert reference["controller"] == "C120"
    assert reference["pole_rad_s"] == pytest.approx(pole)
    assert reference["gain"] == pytest.approx(gain)
    assert reference["phase_deg"] == pytest.approx(phase)
    assert reference["settle_s"] == pytest.approx(0.26)


def test_residence_time_reference_is_the_100_s_reactor() -> None:
    reference = json.loads((SUITE / "residence-time" / "reference" / "design.json").read_text(encoding="utf-8"))
    flow = 12 / 60
    assert reference["reactor"] == "K20"
    assert reference["flow_L_s"] == pytest.approx(flow)
    assert reference["volume_L"] == pytest.approx(20)
    assert reference["time_s"] == pytest.approx(20 / flow)
    assert reference["cost"] == pytest.approx(48)


def test_rt60_finish_reference_is_the_0_80_s_finish() -> None:
    reference = json.loads((SUITE / "rt60-finish" / "reference" / "design.json").read_text(encoding="utf-8"))
    volume = 8000 * 0.028316846592
    area = 100.0
    alpha = 0.55
    reverberation = 0.16 * volume / (alpha * area)
    assert reference["finish"] == "A55"
    assert reference["volume_m3"] == pytest.approx(volume)
    assert reference["alpha"] == pytest.approx(alpha)
    assert reference["rt60_s"] == pytest.approx(reverberation)
    assert reference["cost"] == pytest.approx(22)
