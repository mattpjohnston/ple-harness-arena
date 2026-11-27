from __future__ import annotations

import asyncio
import io
import zipfile
from pathlib import Path

from ple_arena.harnesses.grok_hybrid import HARNESS
from ple_arena.harnesses.grok_hybrid.office import docx_bytes
from ple_arena.interface import ModelReply, TaskMessage
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel


def test_office_packages_use_a_fixed_zip_timestamp() -> None:
    first = docx_bytes("Line current is 1.000000 amperes. Minimum copper area is 2.000000 mm2.\n")
    second = docx_bytes("Line current is 1.000000 amperes. Minimum copper area is 2.000000 mm2.\n")
    assert first == second
    with zipfile.ZipFile(io.BytesIO(first)) as archive:
        assert [info.date_time for info in archive.infolist()] == [(1980, 1, 1, 0, 0, 0)] * len(archive.infolist())


def test_json_reply_leaves_an_existing_table(tmp_path: Path) -> None:
    original = b"reading_id,settlement_mm\n1,1.5\n"
    (tmp_path / "readings.csv").write_bytes(original)
    instruction = (
        "Summarise every row of /app/readings.csv. Stream the file. Write /app/summary.json with n, mean and n_above.\n"
    )
    body = '{"n": 1, "mean": 1.5, "n_above": 0}\n'
    task = TaskMessage(instruction=instruction, workdir="/app")
    model = ScriptedModel([ModelReply(content=body, input_tokens=3, output_tokens=2, model="scripted")])
    outcome = asyncio.run(HARNESS.run(task, LocalBridge(tmp_path, task), model, FakeClock()))
    assert outcome.error is None
    assert (tmp_path / "readings.csv").read_bytes() == original
    assert (tmp_path / "summary.json").read_text() == body
