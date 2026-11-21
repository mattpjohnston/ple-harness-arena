import io
import zipfile
from pathlib import Path

from ple_arena.harnesses.diagnostics.ple_diag.deliverable import check_deliverable_bytes, draft_bytes


def test_text_csv_and_json_drafts_open() -> None:
    for suffix in (".md", ".txt", ".csv", ".json"):
        data = draft_bytes(suffix)
        assert data is not None
        report = check_deliverable_bytes(suffix, data)
        assert report.ok is True, suffix


def test_docx_and_xlsx_drafts_open() -> None:
    for suffix in (".docx", ".xlsx"):
        data = draft_bytes(suffix)
        assert data is not None
        report = check_deliverable_bytes(suffix, data)
        assert report.ok is True, suffix


def test_corrupt_xlsx_fails(tmp_path: Path) -> None:
    garbage = tmp_path / "bad.xlsx"
    garbage.write_bytes(b"this is not a workbook")
    report = check_deliverable_bytes(".xlsx", garbage.read_bytes())
    assert report.ok is False
    assert report.findings[0].detail == "not a zip package"

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("notes.txt", "missing workbook")
    report = check_deliverable_bytes(".xlsx", buffer.getvalue())
    assert report.ok is False
    assert "missing" in report.findings[0].detail


def test_empty_markdown_and_broken_json_fail() -> None:
    assert check_deliverable_bytes(".md", b"   \n").ok is False
    assert check_deliverable_bytes(".json", b"{").ok is False
    assert check_deliverable_bytes(".csv", b"\xff\xfe").ok is False
