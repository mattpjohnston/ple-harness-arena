# Harness interface

Every harness in this repo implements one contract, and the stress suite runs any harness through it. The code is `src/ple_arena/interface.py`; this page explains it. Change the contract only in its own PR, never inside a harness PR.

## The types

- `TaskMessage`: the first message of a PLE task. `instruction`, `workdir` (usually `/app`), `session`, `limits` and `mcp_servers`, with the same meaning as in `docs/upstream/protocol.md` section 1.
- `Bridge`: the task container. `exec`, `read_file`, `write_file` and `http` map one to one onto protocol requests. `log` and `usage` map onto the one-way messages. A harness touches the task only through the bridge.
- `ModelClient`: one chat completion with OpenAI Chat Completions message and tool shapes. It returns a `ModelReply` with content, tool calls and token counts. A harness never builds its own HTTP client for the model.
- `Clock`: `elapsed()`, `remaining()` and `sleep()`. A harness reads time only through the clock, so a test can run a 6-hour task in under a second with `FakeClock`.
- `Outcome`: the harness's result. `final_message` becomes the protocol's `done` message, which rubric graders read. Set `error` only when the harness gives up; deliverables already written are still graded.
- `Harness`: a `name` and `async run(task, bridge, model, clock) -> Outcome`.

## Where code goes

- A harness lives in `src/ple_arena/harnesses/<name>/` and exposes `HARNESS` in its `__init__.py`. Names: `tree_search`, `dual_check`, `time_budget`, `diagnostics`, `self_critic` for harnesses (a) to (e).
- A harness may import from `ple_arena.interface`, `ple_arena.testing` (tests only), the standard library and its own package. It may import another harness's package only once that harness is merged to main.
- Shared helpers that two or more merged harnesses need move to `src/ple_arena/common/` in their own PR.
- Third-party dependencies go in `pyproject.toml` under a dependency group named after the harness (for example `[dependency-groups] dual_check = ["sympy"]`), so CI's `uv sync --all-groups` installs them and each harness's needs stay listed apart. They must be pure Python or ship manylinux wheels for Python 3.11 and 3.12, because the task containers run those versions.

## Rules every harness follows

1. Deliverables first. Parse the deliverable paths from the instruction and write a complete, valid draft of each early. Never end with no files written.
2. Handle `cancel` and the clock. When `clock.remaining()` drops below a margin, stop work and return an `Outcome` with a clear summary.
3. No network except the model, and no web search. No reads outside the task's workdir and the harness's own bundle.
4. Never read graders, reference answers, or anything under `suite/tasks/*/grader*` or `suite/tasks/*/reference*`. The suite runner never copies those into the sandbox, and a test checks this.
5. Report usage. Call `bridge.usage(...)` after every model call, so cost lands in the results file.
6. Deterministic under test. With `ScriptedModel` and `FakeClock`, the same inputs give the same requests.

## The stress suite (built by harness agent f)

`suite/` holds twenty synthetic physical-engineering tasks. They are written from scratch, not copied from PLE, and each one exercises a failure mode from `docs/ple-facts.md`.

Layout per task, `suite/tasks/<task_id>/`:

- `task.json`: `{"id", "discipline", "instruction", "limits": {...}, "deliverables": [paths], "grading": "checks" | "design"}`. Optional `mcp_servers` lists Streamable HTTP servers for that task.
- `workspace/`: the files the harness sees under `/app`.
- `grader.py`: `grade(workdir: Path) -> GradeResult`, deterministic, no model, no network. Design tasks use `s = 0.4 p + 0.6 G O'` from `docs/ple-facts.md`.
- `reference/` (optional): a known good answer, used only by the grader's own tests.
- `mcp.json` (optional): the tool catalogue for the in-process server. The runner does not copy it into the sandbox.

Runner: `uv run python -m ple_arena.suite run --harness <name> [--task <id>] [--model scripted|openai] [--time-scale <k>] --out results/<run_id>.json`.

- It copies only `workspace/` into a fresh scratch directory, builds a `LocalBridge`, picks the model, runs the harness, then grades.
- `--model scripted` takes replies from a fixture and runs in CI. `--model openai` reads `MODEL_BASE_URL`, `MODEL_API_KEY` and `MODEL_NAME` from the environment and runs only on ws, never in CI or in a cloud agent.
- `--time-scale k` makes the clock run k times faster for budget tests.

Results file, `results/<run_id>.json`:

```json
{
  "run_id": "2026-11-21T1200Z-time_budget-scripted",
  "harness": "time_budget",
  "commit": "<git sha>",
  "model": "scripted",
  "tasks": [
    {"id": "beam-deflection-check", "score": 0.82, "hard_constraints_met": true, "seconds": 41.2,
     "first_valid_deliverable_sec": 9.0, "input_tokens": 0, "output_tokens": 0, "error": null}
  ],
  "mean_score": 0.82
}
```

Every harness PR adds at least one results file from a scripted run, so the PR shows the harness running end to end.

## Scripted scoreboard

`uv run python -m ple_arena.suite scoreboard` reads `results/w3-*-20.json` and writes `results/w3-scoreboard.md` and `results/w3-scoreboard.json`.

Each input is one scripted run of all 20 tasks. The file name is `results/w3-<name>-20.json`. The eight harness rows are `naive`, `tree_search`, `dual_check`, `time_budget`, `diagnostics`, `self_critic`, `grok_hybrid` and `gen2_fusion`. `results/w3-gen2_fusion-off-critic-20.json` is that same harness with `PLE_ARENA_GEN2_OFF=critic`, which skips the critic file set. When that variable is set, the run file also has `gen2_off` and the `run_id` ends in `-off-<value>`. Any other scripted `results/w3-<name>-20.json` is an extra row. A file whose `model` is not `scripted` is refused, so a real-model ws run is not a row until this command changes.

The board lists `mean_score` and the summed `input_tokens` and `output_tokens` from each run. It does not write the files when `gen2_fusion` is not above `grok_hybrid`, or when the critic-off run is not below `gen2_fusion`. `bash scripts/w3-scripted-scoreboard.sh` reruns the nine scripted runs and then this command. It does not call a model API.

## Later: the real evaluator

A thin adapter will wrap any `Harness` in the PLE WebSocket server (`serve.py`, built on the kit's `taskbridge.py`) and a `ModelClient` over the `MODEL_*` variables. That adapter is a later wave's job. Nothing in the interface should need to change for it.
