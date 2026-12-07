"""Check deliverable bytes inside the harness.

The bytes come from `read_file`. /opt/harness and /app are separate containers,
so importing ifcopenshell, pypdf, or openpyxl here does not install them in the task.
"""

from __future__ import annotations

import io
import json
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import ifcopenshell
from openpyxl import load_workbook
from pypdf import PdfReader

from ple_arena.harnesses.grok_hybrid.ple_diag.units import check_units_data
from ple_arena.interface import Bridge

Kind = Literal["pdf", "xlsx", "ifc", "units"]


@dataclass(frozen=True)
class Verification:
    kind: Kind
    ok: bool
    detail: str


def verify_bytes(kind: Kind, data: bytes) -> Verification:
    if kind == "pdf":
        return _pdf(data)
    if kind == "xlsx":
        return _xlsx(data)
    if kind == "ifc":
        return _ifc(data)
    if kind == "units":
        return _units(data)
    msg = f"unknown verifier {kind}"
    raise ValueError(msg)


async def verify_read(bridge: Bridge, path: str, kind: Kind) -> Verification:
    data = await bridge.read_file(path)
    if data is None:
        return Verification(kind, False, "read_file returned no bytes")
    return verify_bytes(kind, data)


def _pdf(data: bytes) -> Verification:
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = len(reader.pages)
    except Exception as exc:
        return Verification("pdf", False, f"pypdf could not open the file: {exc}")
    if pages < 1:
        return Verification("pdf", False, "pdf has no pages")
    return Verification("pdf", True, f"{pages} pages")


_DRAFT_CELL = "draft pending diagnostic review."


def _xlsx(data: bytes) -> Verification:
    try:
        workbook = load_workbook(io.BytesIO(data), data_only=False, read_only=True)
    except Exception as exc:
        return Verification("xlsx", False, f"openpyxl could not open the file: {exc}")
    try:
        try:
            if not workbook.sheetnames:
                return Verification("xlsx", False, "workbook has no sheets")
            if not _xlsx_has_content(workbook):
                return Verification("xlsx", False, "workbook is a placeholder")
        except Exception as exc:
            return Verification("xlsx", False, f"openpyxl could not read the file: {exc}")
    finally:
        workbook.close()
    return Verification("xlsx", True, "workbook has values")


def _xlsx_has_content(workbook: Any) -> bool:
    for sheet in workbook.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                value = cell.value
                if value is None:
                    continue
                if isinstance(value, str) and value.startswith("="):
                    return True
                if str(value).strip().lower() != _DRAFT_CELL:
                    return True
    return False


def _ifc(data: bytes) -> Verification:
    with tempfile.NamedTemporaryFile(suffix=".ifc", delete=False) as handle:
        handle.write(data)
        path = Path(handle.name)
    try:
        model = ifcopenshell.open(str(path))
    except Exception as exc:
        return Verification("ifc", False, f"ifcopenshell could not open the file: {exc}")
    finally:
        path.unlink(missing_ok=True)
    count = len(list(model))
    if count < 1:
        return Verification("ifc", False, "ifc has no entities")
    return Verification("ifc", True, f"{count} entities")


def _units(data: bytes) -> Verification:
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        return Verification("units", False, f"units file is not json: {exc}")
    report = check_units_data(payload)
    detail = report.findings[0].detail if report.findings else "no items"
    return Verification("units", report.ok, detail)
