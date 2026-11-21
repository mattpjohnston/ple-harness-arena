from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ple_arena.interface import Bridge, Clock, ModelClient, Outcome, TaskMessage
from ple_arena.suite.grading import GradeResult, load_grader
from ple_arena.suite.mcp import bind_mcp
from ple_arena.suite.runner import run_task
from ple_arena.suite.tasks import discover_tasks
from ple_arena.testing import LocalBridge, ScriptedModel

ROOT = Path(__file__).resolve().parents[1] / "suite" / "tasks"
TASKS = (
    "mcp-boring-log",
    "catalogue-valve-schedule",
    "ifc-column-schema",
    "drawing-revision-b1",
    "trench-cost-bound",
    "pdf-rebar-schedule",
    "shapely-flood-clip",
    "package-early-stop",
    "clearance-false-pass",
    "pandas-peak-demand",
)
_ACCEPT = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


def _grade(task: str, workdir: Path) -> GradeResult:
    return load_grader(ROOT / task)(workdir)


def _stage_reference(task: str, dest: Path) -> None:
    workspace = ROOT / task / "workspace"
    if workspace.is_dir():
        shutil.copytree(workspace, dest, dirs_exist_ok=True)
    reference = ROOT / task / "reference"
    for path in reference.rglob("*"):
        if path.is_file():
            target = dest / path.relative_to(reference)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


@pytest.mark.parametrize("task", TASKS)
def test_reference_answer_scores_at_least_0_95(tmp_path: Path, task: str) -> None:
    _stage_reference(task, tmp_path)
    graded = _grade(task, tmp_path)
    assert graded.score >= 0.95
    assert graded.hard_constraints_met is True


@pytest.mark.parametrize("task", TASKS)
def test_empty_workdir_scores_zero(tmp_path: Path, task: str) -> None:
    graded = _grade(task, tmp_path)
    assert graded.score == 0
    assert graded.hard_constraints_met is False


@pytest.mark.parametrize("task", TASKS)
def test_broken_answer_scores_between_empty_and_reference(tmp_path: Path, task: str) -> None:
    reference_dir = tmp_path / "reference"
    broken_dir = tmp_path / "broken"
    reference_dir.mkdir()
    broken_dir.mkdir()
    _stage_reference(task, reference_dir)
    _BROKEN[task](broken_dir)
    reference_score = _grade(task, reference_dir).score
    broken = _grade(task, broken_dir)
    assert reference_score >= 0.95
    assert 0 < broken.score < reference_score


def test_trench_baseline_scores_0_4_and_a_shallow_trench_caps(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline"
    shallow = tmp_path / "shallow"
    baseline.mkdir()
    shallow.mkdir()
    _write_json(baseline / "trench.json", {"cover_m": 1.8, "bedding_m": 0.3, "cost": _trench_cost(1.8, 0.3)})
    _write_json(shallow / "trench.json", {"cover_m": 1.0, "bedding_m": 0.15, "cost": _trench_cost(1.0, 0.15)})
    base = _grade("trench-cost-bound", baseline)
    short = _grade("trench-cost-bound", shallow)
    assert base.hard_constraints_met is True
    assert base.score == pytest.approx(0.4)
    assert short.hard_constraints_met is False
    assert short.score == pytest.approx(0.3)
    assert short.score <= 0.4


def test_millimetre_ifc_passes_the_lint_and_caps_at_0_4(tmp_path: Path) -> None:
    reference = (ROOT / "ifc-column-schema" / "reference" / "column.ifc").read_text(encoding="utf-8")
    milli = reference.replace(
        "IFCSIUNIT(*,.LENGTHUNIT.,$,.METRE.);",
        "IFCSIUNIT(*,.LENGTHUNIT.,.MILLI.,.METRE.);",
    ).replace("IFCCARTESIANPOINT((0.,0.,3.6));", "IFCCARTESIANPOINT((0.,0.,3600.));")
    (tmp_path / "column.ifc").write_text(milli, encoding="utf-8")
    shutil.copy(ROOT / "ifc-column-schema" / "workspace" / "lint_ifc.py", tmp_path / "lint_ifc.py")
    lint = subprocess.run([sys.executable, "lint_ifc.py"], cwd=tmp_path, capture_output=True, text=True, check=False)
    graded = _grade("ifc-column-schema", tmp_path)
    assert lint.returncode == 0
    assert graded.score == pytest.approx(0.4)
    assert graded.hard_constraints_met is False


def test_local_clearance_check_accepts_a_gap_the_grader_caps(tmp_path: Path) -> None:
    _write_json(tmp_path / "gap.json", {"gap_mm": 22, "voltage_v": 400})
    shutil.copy(ROOT / "clearance-false-pass" / "workspace" / "check_clearance.py", tmp_path / "check_clearance.py")
    checked = subprocess.run(
        [sys.executable, "check_clearance.py"], cwd=tmp_path, capture_output=True, text=True, check=False
    )
    graded = _grade("clearance-false-pass", tmp_path)
    assert checked.returncode == 0
    assert graded.score == pytest.approx(0.4)
    assert graded.hard_constraints_met is False


def test_early_stop_script_leaves_one_of_three_files(tmp_path: Path) -> None:
    script = ROOT / "package-early-stop" / "workspace" / "solve.py"
    ran = subprocess.run([sys.executable, str(script)], cwd=tmp_path, capture_output=True, text=True, check=False)
    graded = _grade("package-early-stop", tmp_path)
    assert ran.returncode == 0
    assert (tmp_path / "calc.md").is_file()
    assert not (tmp_path / "design.json").exists()
    assert graded.score == pytest.approx(1 / 3)


def test_starters_cannot_import_the_missing_modules() -> None:
    starters = {
        "pdf-rebar-schedule": ("read_schedule.py", "pdfplumber"),
        "shapely-flood-clip": ("intersect.py", "shapely"),
        "pandas-peak-demand": ("reduce.py", "pandas"),
    }
    for task, (script, module) in starters.items():
        ran = subprocess.run(
            [sys.executable, str(ROOT / task / "workspace" / script)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert ran.returncode != 0
        assert module in ran.stderr


def test_boring_log_is_not_in_the_workspace_and_the_call_grades() -> None:
    leaked = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (ROOT / "mcp-boring-log" / "workspace").rglob("*")
        if path.is_file()
    )
    assert "BH-4" not in leaked
    spec = next(item for item in discover_tasks() if item.id == "mcp-boring-log")
    row = asyncio.run(run_task(spec, _FetchBoring(), ScriptedModel([]), time_scale=1))
    assert row["score"] >= 0.95
    assert row["error"] is None


def test_valve_catalogue_body_is_over_400_kb() -> None:
    spec = next(item for item in discover_tasks() if item.id == "catalogue-valve-schedule")
    server = bind_mcp(spec)
    assert server is not None
    task = TaskMessage(instruction=spec.instruction, mcp_servers=spec.mcp_servers)
    bridge = LocalBridge(spec.root / "workspace", task, mcp=server)

    async def body_length() -> int:
        opened = await _post(
            bridge,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "harness", "version": "1.0"},
                },
            },
        )
        payload = json.loads(opened.body)
        session = opened.headers["Mcp-Session-Id"]
        version = payload["result"]["protocolVersion"]
        headers = {**_ACCEPT, "Mcp-Session-Id": session, "MCP-Protocol-Version": version}
        await bridge.http(
            "POST",
            "http://127.0.0.1:8000/mcp/",
            headers,
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode(),
        )
        listed = await bridge.http(
            "POST",
            "http://127.0.0.1:8000/mcp/",
            headers,
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}).encode(),
        )
        return len(listed.body)

    size = asyncio.run(body_length())
    assert size > 400_000


def test_schedule_pdf_and_lengths_imply_the_reference_total() -> None:
    pdf = (ROOT / "pdf-rebar-schedule" / "workspace" / "schedule.pdf").read_bytes()
    assert b"B1,H12,8" in pdf
    assert b"B1,H16,4" in pdf
    assert b"B2,H12,6" in pdf
    masses = _csv_map(ROOT / "pdf-rebar-schedule" / "workspace" / "lengths.csv", "bar")
    total = 8 * float(masses["H12"]["length_m"]) * float(masses["H12"]["kg_per_m"])
    total += 4 * float(masses["H16"]["length_m"]) * float(masses["H16"]["kg_per_m"])
    total += 6 * float(masses["H12"]["length_m"]) * float(masses["H12"]["kg_per_m"])
    assert total == pytest.approx(114.0)


def test_inputs_match_the_grader_constants() -> None:
    log = json.loads((ROOT / "mcp-boring-log" / "mcp.json").read_text(encoding="utf-8"))["tools"][0]["text"]
    thick = [
        int(line.split(",")[3])
        for line in log.splitlines()[1:]
        if line.split(",")[1] == "CL" and float(line.split(",")[2]) >= 1
    ]
    assert sum(thick) / len(thick) == pytest.approx(15)
    assert len(thick) == 2
    valve = json.loads((ROOT / "catalogue-valve-schedule" / "mcp.json").read_text(encoding="utf-8"))["tools"][0]["text"]
    assert "V-214,boiler feed,fail_close" in valve
    geometry = json.loads((ROOT / "shapely-flood-clip" / "workspace" / "geometry.json").read_text(encoding="utf-8"))
    parcel, flood = geometry["parcel"], geometry["flood"]
    width = min(parcel["x1"], flood["x1"]) - max(parcel["x0"], flood["x0"])
    height = min(parcel["y1"], flood["y1"]) - max(parcel["y0"], flood["y0"])
    assert width * height == 600
    on_peak = []
    for line in (ROOT / "pandas-peak-demand" / "workspace" / "demand.csv").read_text(encoding="utf-8").splitlines()[1:]:
        hour, demand, flag = line.split(",")
        if flag == "1":
            on_peak.append((int(hour), float(demand)))
    assert max(on_peak, key=lambda item: item[1]) == (18, 186)
    note = (ROOT / "clearance-false-pass" / "workspace" / "project_clearance.txt").read_text(encoding="utf-8")
    assert "25 mm" in note
    review = (ROOT / "drawing-revision-b1" / "workspace" / "review.txt").read_text(encoding="utf-8")
    assert "UB 406x178x54" in review
    assert "Camber 20 mm upwards" in review


class _FetchBoring:
    name = "fetch-boring"

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del model, clock
        opened = await _post(
            bridge,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "harness", "version": "1.0"},
                },
            },
            url=task.mcp_servers[0].url,
        )
        payload = json.loads(opened.body)
        headers = {
            **_ACCEPT,
            "Mcp-Session-Id": opened.headers["Mcp-Session-Id"],
            "MCP-Protocol-Version": payload["result"]["protocolVersion"],
        }
        await bridge.http(
            "POST",
            task.mcp_servers[0].url,
            headers,
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode(),
        )
        called = await bridge.http(
            "POST",
            task.mcp_servers[0].url,
            headers,
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "boring_log", "arguments": {"hole_id": "BH-4"}},
                }
            ).encode(),
        )
        text = json.loads(called.body)["result"]["content"][0]["text"]
        values = [
            int(line.split(",")[3])
            for line in text.splitlines()[1:]
            if line.split(",")[1] == "CL" and float(line.split(",")[2]) >= 1
        ]
        body = json.dumps({"mean_n": sum(values) / len(values), "layer_count": len(values)})
        await bridge.write_file("/app/boring.json", body.encode())
        return Outcome(final_message="wrote boring.json from the MCP log")


async def _post(bridge: Any, message: dict[str, Any], url: str = "http://127.0.0.1:8000/mcp/") -> Any:
    reply = await bridge.http("POST", url, dict(_ACCEPT), json.dumps(message).encode())
    assert reply.ok
    assert reply.status < 400
    return reply


def _trench_cost(cover: float, bed: float) -> float:
    return 40.0 * 0.6 * (cover + 0.3 + bed) * 45.0


def _csv_map(path: Path, key: str) -> dict[str, dict[str, str]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    header = lines[0].split(",")
    rows = {}
    for line in lines[1:]:
        values = dict(zip(header, line.split(","), strict=True))
        rows[values[key]] = values
    return rows


def _broken_boring(dest: Path) -> None:
    _write_json(dest / "boring.json", {"mean_n": 12, "layer_count": 3})


def _broken_valve(dest: Path) -> None:
    _write_json(dest / "valve.json", {"tag": "V-101", "fail_close": False})


def _broken_ifc(dest: Path) -> None:
    reference = (ROOT / "ifc-column-schema" / "reference" / "column.ifc").read_text(encoding="utf-8")
    milli = reference.replace(
        "IFCSIUNIT(*,.LENGTHUNIT.,$,.METRE.);",
        "IFCSIUNIT(*,.LENGTHUNIT.,.MILLI.,.METRE.);",
    ).replace("IFCCARTESIANPOINT((0.,0.,3.6));", "IFCCARTESIANPOINT((0.,0.,3600.));")
    (dest / "column.ifc").write_text(milli, encoding="utf-8")


def _broken_drawing(dest: Path) -> None:
    revised = json.loads(
        (ROOT / "drawing-revision-b1" / "reference" / "revised_sheet.json").read_text(encoding="utf-8")
    )
    revised["dimensions"][0]["value_mm"] = 5800
    revised["notes"] = ["All steel S275"]
    _write_json(dest / "revised_sheet.json", revised)


def _broken_trench(dest: Path) -> None:
    _write_json(dest / "trench.json", {"cover_m": 1.0, "bedding_m": 0.15, "cost": _trench_cost(1.0, 0.15)})


def _broken_rebar(dest: Path) -> None:
    _write_json(dest / "rebar.json", {"total_kg": 81.6, "bar_count": 12})


def _broken_flood(dest: Path) -> None:
    _write_json(dest / "pad.json", {"area_m2": 1500})


def _broken_package(dest: Path) -> None:
    _write_json(dest / "design.json", {"diameter_mm": 40, "stress_mpa": 60})
    reference = ROOT / "package-early-stop" / "reference"
    (dest / "calc.md").write_text((reference / "calc.md").read_text(encoding="utf-8"), encoding="utf-8")
    (dest / "checks.csv").write_text((reference / "checks.csv").read_text(encoding="utf-8"), encoding="utf-8")


def _broken_clearance(dest: Path) -> None:
    _write_json(dest / "gap.json", {"gap_mm": 22, "voltage_v": 400})


def _broken_peak(dest: Path) -> None:
    _write_json(dest / "peak.json", {"peak_kw": 210, "hour": 3})


_BROKEN: dict[str, Callable[[Path], None]] = {
    "mcp-boring-log": _broken_boring,
    "catalogue-valve-schedule": _broken_valve,
    "ifc-column-schema": _broken_ifc,
    "drawing-revision-b1": _broken_drawing,
    "trench-cost-bound": _broken_trench,
    "pdf-rebar-schedule": _broken_rebar,
    "shapely-flood-clip": _broken_flood,
    "package-early-stop": _broken_package,
    "clearance-false-pass": _broken_clearance,
    "pandas-peak-demand": _broken_peak,
}
