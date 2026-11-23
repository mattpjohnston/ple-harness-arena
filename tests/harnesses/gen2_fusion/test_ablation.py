from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ple_arena.harnesses.gen2_fusion import HARNESS
from ple_arena.interface import ModelReply, Outcome, TaskMessage
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel

_SHAFT = (
    "Size a solid circular shaft. Torque is 250 newton metres. "
    "Write /app/design.json with diameter_mm and stress_mpa. "
    "Write /app/calc.md containing the line torque_nm: 250 and a line that starts with diameter_mm: "
    "and the diameter in millimetres. "
    "Write /app/checks.csv with the header check,result and the row shear_ok,true."
)
_SHAFT_REPLY = '{\n  "diameter_mm": 27.685537280513834,\n  "stress_mpa": 60.0\n}\n'


def test_critic_off_keeps_the_json_and_drops_the_synthesised_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PLE_ARENA_GEN2_OFF", "critic")
    outcome = _run(tmp_path, _SHAFT, _SHAFT_REPLY)
    assert outcome.error is None
    design = json.loads((tmp_path / "design.json").read_text(encoding="utf-8"))
    assert design["diameter_mm"] == 27.685537280513834
    note = _text(tmp_path / "calc.md")
    checks = _text(tmp_path / "checks.csv")
    assert "torque_nm: 250" not in note
    assert "shear_ok,true" not in checks


def test_turning_off_the_parent_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLE_ARENA_GEN2_OFF", "parent")
    task = TaskMessage(instruction="Write /app/note.txt containing the line ready.", workdir="/app")
    with pytest.raises(ValueError, match="cannot turn off parent"):
        asyncio.run(HARNESS.run(task, LocalBridge(tmp_path, task), ScriptedModel([]), FakeClock()))


def _run(tmp_path: Path, instruction: str, content: str) -> Outcome:
    task = TaskMessage(instruction=instruction, workdir="/app")
    model = ScriptedModel([ModelReply(content=content, input_tokens=4, output_tokens=2, model="scripted")])
    return asyncio.run(HARNESS.run(task, LocalBridge(tmp_path, task), model, FakeClock()))


def _text(path: Path) -> str:
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")
