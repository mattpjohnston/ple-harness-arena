import asyncio
from pathlib import Path

from ple_arena.interface import Bridge, Clock, Harness, ModelClient, ModelReply, Outcome, TaskMessage
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel


class WriteOneFile:
    name = "write-one-file"

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        reply = await model.complete([{"role": "user", "content": task.instruction}])
        await bridge.write_file("/app/out/answer.md", (reply.content or "").encode())
        await clock.sleep(60)
        return Outcome(final_message="Wrote out/answer.md")


def test_doubles_satisfy_the_protocols(tmp_path: Path) -> None:
    task = TaskMessage(instruction="say hi")
    assert isinstance(LocalBridge(tmp_path, task), Bridge)
    assert isinstance(ScriptedModel([]), ModelClient)
    assert isinstance(FakeClock(), Clock)
    assert isinstance(WriteOneFile(), Harness)


def test_a_harness_runs_offline(tmp_path: Path) -> None:
    task = TaskMessage(instruction="say hi")
    bridge = LocalBridge(tmp_path, task)
    clock = FakeClock(budget_sec=3600)
    outcome = asyncio.run(WriteOneFile().run(task, bridge, ScriptedModel([ModelReply(content="hi")]), clock))
    assert outcome.final_message == "Wrote out/answer.md"
    assert (tmp_path / "out" / "answer.md").read_text() == "hi"
    assert clock.remaining() == 3540


def test_bridge_exec_and_escape(tmp_path: Path) -> None:
    bridge = LocalBridge(tmp_path, TaskMessage(instruction=""))
    result = asyncio.run(bridge.exec("echo ok && exit 3"))
    assert (result.exit_code, result.output.strip()) == (3, "ok")
    assert asyncio.run(bridge.read_file("../../etc/passwd")) is None
    assert asyncio.run(bridge.write_file("/app/../../x", b"no")) is False
