import asyncio
import contextlib
import io
import json
from collections.abc import Callable
from pathlib import Path

from ple_arena.arena import RUBRIC, Ballot, CostRates, HarnessScore, JudgeVote, TaskGrade, run_arena, summarize
from ple_arena.arena.cli import main
from ple_arena.arena.judge import pick_winner
from ple_arena.arena.load import load_tasks
from ple_arena.arena.types import ArenaTask, Cell
from ple_arena.interface import Bridge, Clock, ModelClient, ModelReply, Outcome, TaskMessage, ToolCall
from ple_arena.testing import ScriptedModel


def _tool(name: str) -> ToolCall:
    return ToolCall(id=name, name="exec", arguments="{}")


def _cell(
    harness: str,
    task_id: str,
    *,
    sealed: bool,
    objective: float,
    tool_calls: int,
    turns: int,
    cost: float,
) -> Cell:
    return Cell(
        harness=harness,
        task_id=task_id,
        sealed=sealed,
        objective=objective,
        tool_calls=tool_calls,
        turns=turns,
        cost=cost,
        final_message="done",
        error=None,
        transcript="",
    )


class _Writer:
    def __init__(self, name: str, body: bytes | None) -> None:
        self.name = name
        self.body = body

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del clock
        reply = await model.complete([{"role": "user", "content": task.instruction}])
        if self.body is not None:
            written = await bridge.write_file("/app/out.txt", self.body)
            assert written
        return Outcome(final_message=reply.content or "")


class _Repeat:
    def __init__(self, name: str, turns: int) -> None:
        self.name = name
        self.turns = turns

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del bridge, clock
        for _ in range(self.turns):
            await model.complete([{"role": "user", "content": task.instruction}])
        return Outcome(final_message="done")


class _Stamp:
    def __init__(self, name: str) -> None:
        self.name = name

    async def run(self, task: TaskMessage, bridge: Bridge, model: ModelClient, clock: Clock) -> Outcome:
        del clock
        await model.complete([{"role": "user", "content": task.instruction}])
        written = await bridge.write_file("/app/who.txt", self.name.encode())
        assert written
        return Outcome(final_message=self.name)


class _Vote:
    def __init__(self, name: str, choice: str, rationale: str) -> None:
        self.name = name
        self.choice = choice
        self.rationale = rationale
        self.seen: list[str] = []

    async def vote(self, case: str) -> Ballot:
        self.seen.append(case)
        return Ballot(self.choice, self.rationale)


def _file_grade(workdir: Path) -> TaskGrade:
    path = workdir / "out.txt"
    if path.is_file() and path.read_bytes() == b"ok":
        return TaskGrade(sealed=True, objective=0.5)
    return TaskGrade(sealed=False, objective=0.0)


def _task(task_id: str) -> ArenaTask:
    return ArenaTask(task_id, TaskMessage(instruction=task_id), _file_grade)


def test_run_records_per_cell_metrics() -> None:
    seen: list[tuple[str, str]] = []
    replies = {
        ("writer", "one"): ModelReply(content="a", tool_calls=(_tool("1"), _tool("2"))),
        ("writer", "two"): ModelReply(content="b", tool_calls=(_tool("3"),)),
        ("skipper", "one"): ModelReply(content="c"),
        ("skipper", "two"): ModelReply(content="d", tool_calls=(_tool("4"), _tool("5"), _tool("6"))),
    }

    def factory(harness: str, task_id: str) -> ScriptedModel:
        seen.append((harness, task_id))
        return ScriptedModel([replies[harness, task_id]])

    tasks = (_task("one"), _task("two"))
    report = asyncio.run(
        run_arena(
            (_Writer("writer", b"ok"), _Writer("skipper", None)),
            tasks,
            factory,
            costs=CostRates(per_turn=1, per_tool_call=1),
        )
    )
    by_key = {(cell.harness, cell.task_id): cell for cell in report.cells}
    assert seen == [("writer", "one"), ("writer", "two"), ("skipper", "one"), ("skipper", "two")]
    assert by_key["writer", "one"] == Cell(
        "writer",
        "one",
        True,
        0.5,
        2,
        1,
        3,
        "a",
        None,
        "turn 1: tools=2 content=a",
    )
    assert by_key["writer", "two"] == Cell(
        "writer",
        "two",
        True,
        0.5,
        1,
        1,
        2,
        "b",
        None,
        "turn 1: tools=1 content=b",
    )
    assert (by_key["skipper", "one"].sealed, by_key["skipper", "one"].objective) == (False, 0.0)
    assert (by_key["skipper", "one"].tool_calls, by_key["skipper", "one"].turns) == (0, 1)
    assert by_key["skipper", "two"].tool_calls == 3
    assert by_key["skipper", "two"].cost == 4


def test_cost_from_turns_and_tool_calls() -> None:
    replies = [
        ModelReply(content="a", tool_calls=(_tool("1"), _tool("2"))),
        ModelReply(content="b", tool_calls=(_tool("3"),)),
        ModelReply(content="c", tool_calls=(_tool("4"),)),
    ]

    def factory(harness: str, task_id: str) -> ScriptedModel:
        del harness, task_id
        return ScriptedModel(replies)

    report = asyncio.run(
        run_arena(
            (_Repeat("meter", 3),),
            (_task("job"),),
            factory,
            costs=CostRates(per_turn=2, per_tool_call=0.5),
        )
    )
    cell = report.cells[0]
    assert (cell.turns, cell.tool_calls) == (3, 4)
    assert cell.cost == 3 * 2.0 + 4 * 0.5


def test_scorer_ranks_and_frontier() -> None:
    cells = []
    for task_id in ("one", "two"):
        cells.append(_cell("beta", task_id, sealed=True, objective=1, tool_calls=0, turns=1, cost=4))
        cells.append(_cell("delta", task_id, sealed=True, objective=1, tool_calls=0, turns=1, cost=4))
        cells.append(_cell("alpha", task_id, sealed=True, objective=1, tool_calls=0, turns=1, cost=10))
        cells.append(_cell("gamma", task_id, sealed=False, objective=0, tool_calls=0, turns=1, cost=1))
    rows = summarize(cells)
    assert [row.harness for row in rows] == ["beta", "delta", "alpha", "gamma"]
    assert [row.harness for row in rows if row.on_frontier] == ["beta", "delta", "gamma"]
    beta = rows[0]
    assert beta.sealed_count == 2
    assert beta.task_count == 2
    assert beta.mean_objective == 1
    assert beta.quality == (2 / 2) + 1
    assert beta.mean_cost == 4
    assert rows[2].on_frontier is False


def _grades(table: dict[str, TaskGrade]) -> ArenaTask:
    def grade(workdir: Path) -> TaskGrade:
        path = workdir / "who.txt"
        name = path.read_text() if path.is_file() else ""
        return table.get(name, TaskGrade(False, 0.0))

    return ArenaTask("job", TaskMessage(instruction="do the job"), grade)


def _factory(tool_counts: dict[str, int]) -> Callable[[str, str], ScriptedModel]:
    def factory(harness: str, task_id: str) -> ScriptedModel:
        del task_id
        calls = tuple(_tool(f"{harness}-{index}") for index in range(tool_counts.get(harness, 0)))
        return ScriptedModel([ModelReply(content=harness, tool_calls=calls)])

    return factory


def test_judge_majority_and_tie_break() -> None:
    harnesses = (_Stamp("alpha"), _Stamp("beta"))
    table = {
        "alpha": TaskGrade(True, 1.0),
        "beta": TaskGrade(True, 0.5),
    }
    quiet = _Vote("quiet", "beta", "should not be asked")
    held = asyncio.run(run_arena(harnesses, (_grades(table),), _factory({}), judges=(quiet,), judge_margin=0.0))
    assert held.panel.ran is False
    assert held.panel.votes == ()
    assert quiet.seen == []

    panel = (
        _Vote("j1", "beta", "beta finished the hard part"),
        _Vote("j2", "beta", "same"),
        _Vote("j3", "alpha", "alpha scored higher"),
        _Vote("j4", "stranger", "not in the set"),
    )
    voted = asyncio.run(run_arena(harnesses, (_grades(table),), _factory({}), judges=panel, judge_margin=0.6))
    assert voted.panel.ran is True
    assert voted.panel.close == ("alpha", "beta")
    assert voted.panel.winner == "beta"
    assert [(vote.judge, vote.harness, vote.rationale) for vote in voted.panel.votes] == [
        ("j1", "beta", "beta finished the hard part"),
        ("j2", "beta", "same"),
        ("j3", "alpha", "alpha scored higher"),
        ("j4", "stranger", "not in the set"),
    ]
    assert panel[0].seen[0].startswith(RUBRIC)
    assert "turn 1: tools=0 content=alpha" in panel[0].seen[0]

    tied_quality = {
        "alpha": TaskGrade(True, 1.0),
        "beta": TaskGrade(True, 1.0),
    }
    split_votes = (_Vote("left", "alpha", "alpha"), _Vote("right", "beta", "beta"))
    by_name = asyncio.run(
        run_arena(
            harnesses,
            (_grades(tied_quality),),
            _factory({}),
            judges=split_votes,
            judge_margin=0.0,
        )
    )
    assert by_name.panel.winner == "alpha"

    by_cost = asyncio.run(
        run_arena(
            harnesses,
            (_grades(tied_quality),),
            _factory({"alpha": 4, "beta": 0}),
            judges=(_Vote("left", "alpha", "alpha"), _Vote("right", "beta", "beta")),
            judge_margin=0.0,
        )
    )
    assert by_cost.scores[0].harness == "beta"
    assert by_cost.panel.winner == "beta"

    dear = HarnessScore("alpha", 1, 1, 0.0, 1.0, 5.0, False)
    cheap = HarnessScore("beta", 1, 1, 0.0, 1.0, 1.0, False)
    split_ballot = (JudgeVote("left", "alpha", "alpha"), JudgeVote("right", "beta", "beta"))
    assert pick_winner((dear, cheap), split_ballot) == "beta"
    assert pick_winner((cheap, dear), split_ballot) == "beta"
    same_cost = (
        HarnessScore("beta", 1, 1, 0.0, 1.0, 1.0, False),
        HarnessScore("alpha", 1, 1, 0.0, 1.0, 1.0, False),
    )
    assert pick_winner(same_cost, split_ballot) == "alpha"


def test_cli_prints_score_cost_frontier_and_panel() -> None:
    grades = {"alpha": TaskGrade(True, 1.0), "beta": TaskGrade(True, 1.0)}
    harnesses = {"alpha": _Stamp("alpha"), "beta": _Stamp("beta")}

    def loader(name: str) -> _Stamp:
        return harnesses[name]

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = main(
            [
                "run",
                "--harnesses",
                "alpha,beta",
                "--judge-margin",
                "1",
                "--per-turn",
                "2",
                "--per-tool-call",
                "0.5",
            ],
            model_factory=_factory({"alpha": 0, "beta": 2}),
            judges=(
                _Vote("j-one", "beta", "beta is the pick"),
                _Vote("j-two", "beta", "agree"),
                _Vote("j-three", "alpha", "alpha"),
            ),
            tasks=(_grades(grades),),
            harness_loader=loader,
        )
    assert code == 0
    out = buffer.getvalue()
    assert "| alpha | 1/1 | 1.0000 | 2.0000 | 2.0000 | yes |" in out
    assert "| beta | 1/1 | 1.0000 | 2.0000 | 3.0000 | no |" in out
    assert "- alpha" in out
    assert "Winner: beta." in out
    assert "j-one" in out
    assert "beta is the pick" in out


def test_cli_refuses_to_call_a_model() -> None:
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        code = main(["run", "--harnesses", "missing"])
    assert code == 2
    assert "model service" in err.getvalue()


def test_suite_loader_reads_sealed_and_objective(tmp_path: Path) -> None:
    beam = tmp_path / "tasks" / "beam"
    score = tmp_path / "tasks" / "score"
    beam.mkdir(parents=True)
    score.mkdir()
    (beam / "task.json").write_text(
        json.dumps({"id": "beam", "instruction": "check the beam", "limits": {"agent_timeout_sec": 10}})
    )
    (beam / "grader.py").write_text(
        "class Grade:\n"
        "    def __init__(self) -> None:\n"
        "        self.sealed = True\n"
        "        self.objective = 0.5\n"
        "\n"
        "def grade(workdir):\n"
        "    return Grade()\n"
    )
    (score / "task.json").write_text(json.dumps({"id": "score", "instruction": "score it"}))
    (score / "grader.py").write_text(
        "class Grade:\n    hard_constraints_met = True\n    score = 1\n\ndef grade(workdir):\n    return Grade()\n"
    )
    loaded = load_tasks(tmp_path)
    assert [task.id for task in loaded] == ["beam", "score"]
    assert loaded[0].message.instruction == "check the beam"
    assert loaded[0].message.limits.agent_timeout_sec == 10
    assert loaded[0].grade(tmp_path) == TaskGrade(True, 0.5)
    assert loaded[1].grade(tmp_path) == TaskGrade(True, 1.0)
