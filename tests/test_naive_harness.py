import asyncio
import json
from pathlib import Path

from ple_arena.harnesses.naive import NaiveHarness
from ple_arena.interface import ModelReply, TaskMessage
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel


def test_naive_writes_the_reply_and_reports_usage(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Compute it. Write /app/power.json with the number.")
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel(
        [ModelReply(content='{"shaft_power_kw": 1}', input_tokens=3, output_tokens=4, model="scripted")]
    )
    outcome = asyncio.run(NaiveHarness().run(task, bridge, model, FakeClock(budget_sec=100)))
    written = json.loads((tmp_path / "power.json").read_text(encoding="utf-8"))
    assert written == {"shaft_power_kw": 1}
    assert bridge.usage_records == [("scripted", 3, 4, 0)]
    assert outcome.final_message.startswith("Wrote 1 file")
    assert outcome.error is None


def test_naive_uses_answer_txt_when_the_instruction_names_no_path(tmp_path: Path) -> None:
    task = TaskMessage(instruction="Say hello.")
    bridge = LocalBridge(tmp_path, task)
    model = ScriptedModel([ModelReply(content="hello", input_tokens=1, output_tokens=1)])
    asyncio.run(NaiveHarness().run(task, bridge, model, FakeClock()))
    assert (tmp_path / "answer.txt").read_text(encoding="utf-8") == "hello"
