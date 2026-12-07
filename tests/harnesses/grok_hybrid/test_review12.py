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
from ple_arena.harnesses.grok_hybrid.office import docx_bytes, render_deliverable
from ple_arena.harnesses.grok_hybrid.ple_diag.deliverable import check_deliverable_bytes
from ple_arena.harnesses.grok_hybrid.ple_diag.units import check_units_data
from ple_arena.harnesses.grok_hybrid.runtime import task_shell
from ple_arena.harnesses.grok_hybrid.toolbelt import packages_needed, stage_named_packages, stage_solver_wheels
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
    book.active["A1"] = 48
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
        self.results: list[ExecResult] = []

    async def exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        self.commands.append(command)
        result = await super().exec(command, timeout_sec)
        self.results.append(result)
        return result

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
    assert (tmp_path / ".wheels" / "site" / "pulp" / "__init__.py").is_file()
    assert any(result.exit_code == 0 and ".wheels/site" in result.output for result in bridge.results)


_COMPOUND = (
    "python3 -c 'import pulp; print(pulp.__file__)'",
    "FOO=1 python3 -c 'import pulp; print(pulp.__file__)'",
    "if true; then python3 -c 'import pulp; print(pulp.__file__)'; fi",
    "for i in 1; do python3 -c 'import pulp; print(pulp.__file__)'; done",
    "(python3 -c 'import pulp; print(pulp.__file__)')",
    "{ python3 -c 'import pulp; print(pulp.__file__)'; }",
    "mkdir -p sub && cd sub && python3 -c 'import pulp; print(pulp.__file__)'",
    "true && python3 -c 'import pulp; print(pulp.__file__)'",
    "true; python3 -c 'import pulp; print(pulp.__file__)'",
    "echo hi | python3 -c 'import pulp; print(pulp.__file__)'",
    "cat <<'EOF' > s.py\nimport pulp\nprint(pulp.__file__)\nEOF\npython3 s.py",
    "set -e\npython3 -c 'import pulp; print(pulp.__file__)'",
    "export FOO=1\npython3 -c 'import pulp; print(pulp.__file__)'",
    "# comment\npython3 -c 'import pulp; print(pulp.__file__)'",
)


def test_compound_bash_can_import_a_staged_wheel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _plant(tmp_path / "cache", monkeypatch)
    task = TaskMessage(instruction="Use pulp. Write plan.md.", workdir="/app")
    bridge = LocalBridge(tmp_path, task)
    assert asyncio.run(stage_solver_wheels(bridge, task, FakeClock()))
    for command in _COMPOUND:
        result = asyncio.run(bridge.exec(task_shell(command), timeout_sec=30))
        assert result.exit_code == 0, command
        assert ".wheels/site" in result.output


def test_filename_dots_and_bare_without_do_not_misfire() -> None:
    assert packages_needed("Do not read /app/spec.pdf with pypdf.") == ()
    assert packages_needed("Do not build /app/out.xlsx with openpyxl.") == ()
    assert packages_needed("Do not run /app/solve.py with pulp.") == ()
    assert packages_needed("Do not use version 3.3 of pulp.") == ()
    assert packages_needed("Use pulp to solve the dispatch without slack variables.") == ("pulp",)
    assert packages_needed("Use shapely to compute polygon area without holes.") == ("shapely",)
    assert packages_needed("Solve the linear programming model.") == ("pulp",)
    assert packages_needed("Solve the integer programming model.") == ("pulp",)
    assert packages_needed("Solve the LP.") == ("pulp",)


def test_failed_import_stages_the_wheel_unless_forbidden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _plant(tmp_path / "cache", monkeypatch)
    allowed = TaskMessage(instruction="Write plan.md.", workdir="/app")
    bridge = _Recording(tmp_path, allowed)
    asyncio.run(HARNESS.run(allowed, bridge, _import_then_finish(), FakeClock()))
    assert any(result.exit_code == 0 and ".wheels/site" in result.output for result in bridge.results)

    forbidden_dir = tmp_path / "forbidden"
    forbidden_dir.mkdir()
    forbidden = TaskMessage(instruction="Do not use pulp. Write plan.md.", workdir="/app")
    quiet = _Recording(forbidden_dir, forbidden)
    asyncio.run(HARNESS.run(forbidden, quiet, _import_then_finish(), FakeClock()))
    assert not (forbidden_dir / ".wheels" / "site" / "pulp" / "__init__.py").is_file()


def test_many_office_parts_and_capped_text_open(tmp_path: Path) -> None:
    del tmp_path
    base = docx_bytes("The span is 12 m.\n")
    packed = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(base)) as source, zipfile.ZipFile(packed, "w") as target:
        for info in source.infolist():
            target.writestr(info.filename, source.read(info.filename))
        extra = 65 - len(source.infolist())
        for index in range(extra):
            target.writestr(f"word/media/figure-{index}.xml", b"<figure/>")
    report = check_deliverable_bytes(".docx", packed.getvalue())
    assert report.ok, report.findings[0].detail

    book = Workbook()
    active = book.active
    assert active is not None
    active["A1"] = 48
    for index in range(2, 62):
        book.create_sheet(f"S{index}")
    payload = io.BytesIO()
    book.save(payload)
    opened = check_deliverable_bytes(".xlsx", payload.getvalue())
    assert opened.ok, opened.findings[0].detail

    truncated = b'{"note":"' + (b"a" * 10_000_000)
    capped = _deliverable_report("notes.json", truncated[:10_000_000])
    assert capped.ok, capped.findings[0].detail
    markdown = b"# Notes\n" + (b"a" * (10_000_000 - 9)) + b"\xe2"
    text = _deliverable_report("notes.md", markdown)
    assert text.ok, text.findings[0].detail


def test_empty_or_draft_xlsx_does_not_pass(tmp_path: Path) -> None:
    del tmp_path
    empty = Workbook()
    raw = io.BytesIO()
    empty.save(raw)
    report = _deliverable_report("book.xlsx", raw.getvalue())
    assert not report.ok

    draft = Workbook()
    sheet = draft.active
    assert sheet is not None
    sheet["A1"] = "Draft pending diagnostic review."
    saved = io.BytesIO()
    draft.save(saved)
    again = _deliverable_report("book.xlsx", saved.getvalue())
    assert not again.ok

    real = Workbook()
    cell = real.active
    assert cell is not None
    cell["A1"] = 48
    body = io.BytesIO()
    real.save(body)
    assert _deliverable_report("book.xlsx", body.getvalue()).ok


def test_unrelated_do_not_does_not_block_the_package() -> None:
    assert packages_needed("Use pulp to solve the dispatch and do not exceed 50 MW.") == ("pulp",)
    assert packages_needed("Use openpyxl to build /app/out.xlsx and do not hardcode totals.") == ("openpyxl",)
    assert packages_needed("Read /app/spec.pdf with pypdf; don't skip the appendix.") == ("pypdf",)
    assert packages_needed("Use shapely to compute polygon overlap; do not include buffer zones.") == ("shapely",)
    assert packages_needed("Don't forget to write /app/out.xlsx with openpyxl.") == ("openpyxl",)
    assert packages_needed("Do not round intermediate values when solving the LP with pulp.") == ("pulp",)
    assert packages_needed("You must not use pulp.") == ()


def test_second_wheel_keeps_execute_only_cbc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    with zipfile.ZipFile(cache / "pulp-3.3.2-py3-none-any.whl", "w") as archive:
        archive.writestr("pulp/__init__.py", "VERSION = '3.3.2'\n")
        archive.writestr("pulp/solverdir/cbc/linux/i64/cbc", b"#!/bin/sh\nexit 0\n")
    with zipfile.ZipFile(cache / "pypdf-7.1.1-py3-none-any.whl", "w") as archive:
        archive.writestr("pypdf/__init__.py", "pages = 1\n")
    monkeypatch.setattr(toolbelt_module, "_ROOT", cache)
    task = TaskMessage(instruction="Use pulp and pypdf.", workdir="/app")
    bridge = LocalBridge(tmp_path, task)
    clock = FakeClock()
    assert asyncio.run(stage_named_packages(bridge, task, clock, ("pulp",)))
    cbc = tmp_path / ".wheels" / "site" / "pulp" / "solverdir" / "cbc" / "linux" / "i64" / "cbc"
    cbc.chmod(0o101)
    assert asyncio.run(stage_named_packages(bridge, task, clock, ("pypdf",)))
    assert (tmp_path / ".wheels" / "site" / "pypdf" / "__init__.py").is_file()
    assert cbc.stat().st_mode & 0o111
    assert asyncio.run(stage_named_packages(bridge, task, clock, ("pulp",)))
    assert cbc.stat().st_mode & 0o111


def test_non_utf8_capped_text_fails_the_check() -> None:
    prefix = b"temp,val\n25\xb0C,1\n"
    raw = prefix + b"0" * (10_000_000 - len(prefix))
    report = _deliverable_report("temps.csv", raw)
    assert not report.ok
    assert "utf-8" in report.findings[0].detail


def test_corrupt_worksheet_xml_fails_the_check() -> None:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet["A1"] = 48
    buffer = io.BytesIO()
    book.save(buffer)
    packed = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(buffer.getvalue())) as source, zipfile.ZipFile(packed, "w") as target:
        for info in source.infolist():
            payload = source.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                payload = payload.replace(
                    b'<sheetData><row r="1"><c r="A1" t="n"><v>48</v></c></row></sheetData>',
                    b'<sheetData><row r="2"><c r="A2"><broken</sheetData>',
                )
            target.writestr(info, payload)
    report = _deliverable_report("book.xlsx", packed.getvalue())
    assert not report.ok
    assert "openpyxl" in report.findings[0].detail


def _import_then_finish() -> ScriptedModel:
    return ScriptedModel(
        [
            ModelReply(
                content=None,
                tool_calls=(
                    ToolCall(
                        id="e1",
                        name="exec",
                        arguments=json.dumps({"command": "python3 -S -c 'import pulp; print(pulp.__file__)'"}),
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


def _plant(cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache.mkdir()
    with zipfile.ZipFile(cache / "pulp-3.3.2-py3-none-any.whl", "w") as archive:
        archive.writestr("pulp/__init__.py", "VERSION = '3.3.2'\n")
    monkeypatch.setattr(toolbelt_module, "_ROOT", cache)
