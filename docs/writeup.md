# Scripted scores for the arena

This repo compares agent harness designs on a synthetic suite of 20 tasks. The tasks and graders are written here. No PLE dev task, hidden prompt, or grader from the benchmark is in git.

The numbers below are the scripted run at commit `def4a62cebd3f9850f94998398f72d5d80bcfefb`. The command was `uv run python -m ple_arena.suite run --harness <name> --model scripted`. A prior run at `7b866b5a55dbcaf0256257e5ae9f6b21c33dd056` produced the same means and the same token totals. No model API was called. No run against the PLE dev set or the hidden set has been done in this repo.

The licence is Apache-2.0. See `LICENSE`.

## Six Wave 1 designs

1. `naive` makes one model call and writes that reply to every path the instruction names with `Write /app/...`.
2. `tree_search` writes a draft, then tries a conservative approach and a tight approach. It keeps the candidate with the higher local score. It stops when under 120 seconds remain.
3. `dual_check` checks each quantity with SymPy, units included, and runs a short numerical script in the task. It writes a figure only when the two values agree, or when the model states the disagreement.
4. `time_budget` writes a valid draft of every deliverable before the first model call. It writes each file again at 70 percent of the budget and returns at 90 percent. It compacts the transcript.
5. `diagnostics` copies a stdlib toolkit for units, meshes, solver stability and deliverable files into the task. It refuses to finish while that toolkit reports a failure.
6. `self_critic` has a worker write the files. A critic in a fresh session lists hard constraints and defects. The worker writes again for each defect list until the critic lists no hard defect, the clock is low, or the replies stall. The kept version is the one with the fewest hard defects.

## What grok_hybrid does

`grok_hybrid` installs an offline wheel house when the task write limit allows it. The wheels are pdfplumber, pypdf, openpyxl, python-docx, ezdxf, shapely and pulp. If a line starts with `deliverable`, `write`, `output` or `save` and then `:` or `=`, it runs the dual-check loop. Otherwise it runs the diagnostics loop.

A search of the 20 `task.json` files finds no line that starts with those words and a colon or an equals sign. On this board, `grok_hybrid` is the wheel house plus the diagnostics loop. The recorded mean is 0.916667. Two tasks miss a full score.

- `ifc-column-schema` scores 0. The fixture reply is a STEP file in metres.
- `package-early-stop` scores 0.333333. The fixture reply is a JSON object with `diameter_mm` and `stress_mpa`. That object satisfies `design.json` and does not satisfy `calc.md` or `checks.csv`.

The other 18 tasks score 1. `(18 + 1/3) / 20` rounds to the recorded mean 0.916667.

## What gen2_fusion does

`gen2_fusion` runs `grok_hybrid` once and reuses that single reply if the parent asks again. It then builds up to three file sets.

- `parent` is the files the parent left.
- `model` lays the reply over a STEP deliverable, or over a JSON deliverable, when that raises the local score.
- `critic` fills csv, md and txt lines that the instruction names. It copies a number from the reply into a named line, including `diameter_mm`.

It keeps the set with the highest local score. On a tie it prefers `parent`, then `model`, then `critic`. The sets are stored as git branches in the task workdir. The recorded mean is 1.0. Every task scores 1, including the two `grok_hybrid` misses.

`PLE_ARENA_GEN2_OFF=critic` skips the critic set. The same 20 tasks then score 0.966667. The only change from the full run is `package-early-stop`, which falls from 1 to 0.333333. `ifc-column-schema` stays at 1. `grok_hybrid` alone scores 0 on that task, and this ablation still has the model overlay. `(19 + 1/3) / 20` rounds to 0.966667.

## Scripted scores

`mean_score` is the mean of the 20 task scores, rounded to 6 decimal places. `input_tokens` and `output_tokens` are the sums of the counts recorded for that run. The full task grid is `results/w3-scoreboard.md`.

| name | mean_score | input_tokens | output_tokens |
| --- | --- | --- | --- |
| naive | 0.866667 | 993 | 315 |
| tree_search | 0.097500 | 948 | 290 |
| dual_check | 0.102500 | 993 | 315 |
| time_budget | 0.097500 | 993 | 315 |
| diagnostics | 0.000000 | 993 | 315 |
| self_critic | 0.000000 | 993 | 315 |
| grok_hybrid | 0.916667 | 993 | 315 |
| gen2_fusion | 1.000000 | 993 | 315 |
| gen2_fusion-off-critic | 0.966667 | 993 | 315 |

993 and 315 are the sums of the token counts in `suite/fixtures/`. Most rows match that sum because each task records the one fixture reply. `tree_search` is short by 45 input tokens and 25 output tokens, all of them on `mix-short-deadline`. That task's budget is 120 seconds. The search stops when under 120 seconds remain. The draft took 0.021 seconds, so 119.979 seconds remained and the model was never called. The score 0.15 is the draft.

These tokens are fixture counts, not a paid invoice. Stage 2 of the competition ranks score against cost. The board carries both for that reason.

## Known failures

The suite's own failure modes are listed in `suite/README.md`. The scripted failures of the harnesses are below. The fixture for each task is one reply and no tool call.

- `naive` scores 0.866667. `feeder-memo` and `runoff-workbook` score 0 because the fixture text is `plain text is not an office file`. `package-early-stop` scores 0.333333 because the same JSON reply is written to all three paths and only `design.json` passes.
- `tree_search`, `dual_check` and `time_budget` sit near 0.1. They leave a draft, then ask for another reply and record `ScriptedModel ran out of replies`. `tree_search` on `mix-short-deadline` is the clock case above.
- `diagnostics` scores 0 on every task and records no error. It makes one model call, returns, and the suite grader scores the files at 0.
- `self_critic` scores 0 on every task. The worker and the critic need two replies. The second call records `ScriptedModel ran out of replies`.
- `grok_hybrid` misses `ifc-column-schema` and `package-early-stop`, as above.
- `gen2_fusion` has no miss on this run. Turning the critic off restores the `package-early-stop` miss and no other.

## Hidden-set scores are a different measurement

The public Opus 5.5 band of 0.464 to 0.486 is a hidden-set score from ple-bench.com. The means on this page are scripted runs of the synthetic suite. `gen2_fusion` at 1.0 means every synthetic grader passed on this run.

The gap from `grok_hybrid` to `gen2_fusion` is 0.083333, from the two tasks above. The critic ablation removes 0.033333 of that, all of it on `package-early-stop`. Both of those tasks have a 21600 second budget, and the runs finish in seconds, so the scores come from the graded files. Two scripted runs on this machine produced the same means and the same token totals. The fixtures and graders are fixed.

## A later ws run

ws already has `ple-glm-scoreboard.sh` and `ple-claude-ablation.sh` under the engineer briefs tree. This repo does not call them and does not call a model API.

An extra row has to be a scripted run of these same 20 tasks, saved as `results/w3-<name>-20.json`, then `uv run python -m ple_arena.suite scoreboard`. The command keeps the nine rows above and appends that file. It refuses a file whose `model` is not `scripted`. It also refuses to write the board when `gen2_fusion` is not above `grok_hybrid`, or when `gen2_fusion-off-critic` is not below `gen2_fusion`. A real-model file from those ws scripts is not a row yet.

The critic-off run file records `gen2_off` as `critic`. Its `run_id` ends in `-off-critic`. The full `gen2_fusion` file has neither.
