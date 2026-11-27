"""Regressions from the PR #12 merge-gate review. P0 and P1 only."""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path

import pytest
from openpyxl import Workbook

from ple_arena.harnesses.grok_hybrid import HARNESS
from ple_arena.harnesses.grok_hybrid import toolbelt as toolbelt_module
from ple_arena.harnesses.grok_hybrid.cross_check import deliverable_paths, run_cross_check
from ple_arena.harnesses.grok_hybrid.gate import _deliverable_report
from ple_arena.harnesses.grok_hybrid.office import render_deliverable
from ple_arena.harnesses.grok_hybrid.ple_diag.units import check_units_data
from ple_arena.harnesses.grok_hybrid.toolbelt import packages_needed
from ple_arena.interface import ExecResult, ModelReply, TaskMessage, ToolCall
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel

_CABLE = (
    "Write a short cable-sizing memo as a Word document. The feeder is three-phase, "
    "75 kW, 400 V line to line, power factor of 0.9, and 55 metres of copper with resistivity "
    "of 1.724e-8 ohm metres. Hold the voltage drop to 2.5% of 400 V. Line current "
    "is power divided by the square root of 3, the voltage and the power factor. "
    "State the line current in amperes and the minimum copper area in mm2. Write /app/memo.docx."
)
_SHEET = (
    "Build a live workbook. Rainfall is 48 mm. Area is 12500 square metres. "
    "Runoff coefficient is 0.62. Put rainfall in B1. Write /app/quantities.xlsx."
)


def test_forbidden_library_mentions_do_not_stage_wheels() -> None:
    forbidden_pulp = "pulp is not installed, and you cannot add packages. Solve the dispatch without that module."
    forbidden_shapely = "shapely is not installed. Do not import shapely."
    assert packages_needed(forbidden_pulp) == ()
    assert packages_needed(forbidden_shapely) == ()


def test_xlsx_and_unnamed_solver_or_geometry_cues_stage_wheels() -> None:
    assert "openpyxl" in packages_needed("Write /app/quantities.xlsx")
    assert "pulp" in packages_needed("Solve the mixed-integer program for the shifts.")
    assert "shapely" in packages_needed("Compute the polygon area of the site boundary.")


def test_relative_office_paths_stay_the_requested_files() -> None:
    assert deliverable_paths("Deliverable: calc.docx\n", "/app") == ["calc.docx"]
    assert deliverable_paths("Deliverable: out/calc.xlsx\n", "/app") == ["out/calc.xlsx"]


def test_pdf_and_ifc_are_not_replaced_with_markdown(tmp_path: Path) -> None:
    planted = b"%PDF-1.4 planted\n"
    (tmp_path / "report.pdf").write_bytes(planted)
    (tmp_path / "model.ifc").write_bytes(b"ISO-10303-21 planted\n")
    task = TaskMessage(
        instruction="[cross-check]\nDeliverable: /app/report.pdf\nDeliverable: /app/model.ifc\n",
        workdir="/app",
    )
    outcome = asyncio.run(run_cross_check(task, LocalBridge(tmp_path, task), ScriptedModel([]), FakeClock()))
    assert outcome.error == "unsupported deliverable"
    assert (tmp_path / "report.pdf").read_bytes() == planted
    assert (tmp_path / "model.ifc").read_bytes() == b"ISO-10303-21 planted\n"


def test_prompt_text_is_not_solved_into_an_office_file() -> None:
    assert render_deliverable("memo.docx", _CABLE) is None
    assert render_deliverable("quantities.xlsx", _SHEET) is None


def test_compound_units_and_slash_expressions() -> None:
    cases = (
        ("15 kNm2", "kN*m^2"),
        ("10 kgm2", "kg*m^2"),
        ("1/s * m", "m/s"),
        ("1/m/s", "1/(m*s)"),
        ("50 1/s", "Hz"),
        ("2.5%", "%"),
    )
    for quantity, dimension in cases:
        report = check_units_data({"items": [{"name": "q", "quantity": quantity, "dimension": dimension}]})
        assert report.ok, (quantity, report.findings[0].detail)


def test_many_sheet_workbook_opens() -> None:
    book = Workbook()
    book.active.title = "S1"
    for index in range(2, 62):
        book.create_sheet(f"S{index}")
    buffer = io.BytesIO()
    book.save(buffer)
    report = _deliverable_report("book.xlsx", buffer.getvalue())
    assert report.ok, report.findings[0].detail


def test_capped_zip_read_does_not_fail_the_gate() -> None:
    raw = b"PK\x03\x04" + (b"\x00" * (10_000_000 - 4))
    report = _deliverable_report("book.xlsx", raw)
    assert report.ok, report.findings[0].detail


class _Recording(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage) -> None:
        super().__init__(workdir, task)
        self.commands: list[str] = []
        self.writes: list[str] = []

    async def exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        self.commands.append(command)
        return await super().exec(command, timeout_sec)

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        self.writes.append(path)
        return await super().write_file(path, content, append=append)


def test_generic_deliverable_heading_keeps_tools(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Deliverable: /app/note.md\n\nWrite the note.\n", workdir="/app")
    bridge = LocalBridge(tmp_path, task)
    watcher = _ToolWatcher(
        ScriptedModel(
            [
                ModelReply(
                    content=None,
                    tool_calls=(
                        ToolCall(
                            id="w1",
                            name="write_file",
                            arguments=json.dumps({"path": "note.md", "content": "Note.\n"}),
                        ),
                        ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": "Wrote note.md."})),
                    ),
                    input_tokens=1,
                    output_tokens=1,
                    model="scripted",
                )
            ]
        )
    )
    outcome = asyncio.run(HARNESS.run(task, bridge, watcher, FakeClock()))
    assert watcher.tools, outcome.final_message
    assert "figure:" not in (tmp_path / "note.md").read_text()


class _ToolWatcher:
    def __init__(self, inner: ScriptedModel) -> None:
        self.inner = inner
        self.tools: list[dict[str, object]] | None = None

    async def complete(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]] | None = None,
        **options: object,
    ) -> ModelReply:
        self.tools = tools
        return await self.inner.complete(messages, tools, **options)


def test_agent_exec_can_import_a_staged_wheel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    with zipfile.ZipFile(cache / "pulp-3.3.2-py3-none-any.whl", "w") as archive:
        archive.writestr("pulp/__init__.py", "VERSION = '3.3.2'\n")
    monkeypatch.setattr(toolbelt_module, "_ROOT", cache)
    task = TaskMessage(instruction="Use pulp. Write plan.md.", workdir="/app")
    bridge = _Recording(tmp_path, task)
    model = ScriptedModel(
        [
            ModelReply(
                content=None,
                tool_calls=(
                    ToolCall(
                        id="e1",
                        name="exec",
                        arguments=json.dumps({"command": "python3 -c 'import pulp; print(pulp.__file__)'"}),
                    ),
                    ToolCall(
                        id="w1",
                        name="write_file",
                        arguments=json.dumps({"path": "plan.md", "content": "Plan.\n"}),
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
    assert any("PYTHONPATH=.wheels/site" in command for command in bridge.commands)
    assert (tmp_path / ".wheels" / "site" / "pulp" / "__init__.py").is_file()
