from __future__ import annotations

import asyncio
import io
import json
import socket
import tempfile
from pathlib import Path

import ifcopenshell
import pytest
from openpyxl import Workbook
from pypdf import PdfWriter

from ple_arena.harnesses.grok_hybrid.verify import Verification, verify_bytes, verify_read
from ple_arena.interface import ExecResult, TaskMessage
from ple_arena.testing import LocalBridge


class RecordingBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage) -> None:
        super().__init__(workdir, task)
        self.commands: list[str] = []

    async def exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        self.commands.append(command)
        return await super().exec(command, timeout_sec)


def test_verifier_checks_read_file_bytes_and_does_not_exec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse_connect(*_args: object, **_kwargs: object) -> None:
        msg = "verifier opened a network connection"
        raise AssertionError(msg)

    monkeypatch.setattr(socket, "create_connection", refuse_connect)
    _write_pdf(tmp_path / "note.pdf")
    _write_xlsx(tmp_path / "sheet.xlsx")
    _write_ifc(tmp_path / "model.ifc")
    (tmp_path / "units.json").write_text(
        json.dumps({"items": [{"name": "moment", "quantity": "20 kNm", "dimension": "N*m"}]}),
        encoding="utf-8",
    )
    task = TaskMessage(instruction="Check the deliverables.", workdir="/app")
    bridge = RecordingBridge(tmp_path, task)

    pdf, xlsx, ifc, units = asyncio.run(_read_all(bridge))

    assert pdf.ok, pdf.detail
    assert xlsx.ok, xlsx.detail
    assert ifc.ok, ifc.detail
    assert units.ok, units.detail
    assert bridge.commands == []
    assert list(tmp_path.glob("*.whl")) == []


def test_verifier_rejects_bytes_that_are_not_the_format() -> None:
    assert verify_bytes("pdf", b"not a pdf").ok is False
    assert verify_bytes("xlsx", b"not a workbook").ok is False
    assert verify_bytes("ifc", b"not an ifc").ok is False
    assert verify_bytes("units", b'{"items": [{"name": "q", "quantity": "10 kN", "dimension": "m"}]}').ok is False


async def _read_all(bridge: RecordingBridge) -> tuple[Verification, Verification, Verification, Verification]:
    pdf = await verify_read(bridge, "note.pdf", "pdf")
    xlsx = await verify_read(bridge, "sheet.xlsx", "xlsx")
    ifc = await verify_read(bridge, "model.ifc", "ifc")
    units = await verify_read(bridge, "units.json", "units")
    return pdf, xlsx, ifc, units


def _write_pdf(path: Path) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    buffer = io.BytesIO()
    writer.write(buffer)
    path.write_bytes(buffer.getvalue())


def _write_xlsx(path: Path) -> None:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet["A1"] = "reaction"
    buffer = io.BytesIO()
    book.save(buffer)
    path.write_bytes(buffer.getvalue())


def _write_ifc(path: Path) -> None:
    model = ifcopenshell.file(schema="IFC4")
    model.create_entity("IfcProject", GlobalId=ifcopenshell.guid.new(), Name="Span")
    with tempfile.NamedTemporaryFile(suffix=".ifc", delete=False) as handle:
        temp = Path(handle.name)
    model.write(str(temp))
    path.write_bytes(temp.read_bytes())
    temp.unlink()
