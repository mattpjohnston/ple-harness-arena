from __future__ import annotations

from ple_arena.harnesses.grok_hybrid.ple_diag.deliverable import check_deliverable_bytes


def test_csv_field_longer_than_the_parser_default_opens() -> None:
    field = "x" * 200_000
    report = check_deliverable_bytes(".csv", f"item,value\n{field},1\n".encode())
    assert report.ok


def test_csv_field_past_the_read_cap_is_a_failed_report() -> None:
    field = "y" * 10_000_001
    report = check_deliverable_bytes(".csv", f"item\n{field}\n".encode())
    assert report.ok is False
