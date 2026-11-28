# ple-harness-arena

Six agent-harness designs for Google's [Physical-Engineering's Last Exam](https://ple-bench.com) (PLE), built side by side so they can be scored against each other and the best parts fused.

Private until Matt decides otherwise. Nothing here is submitted anywhere.

## Layout

- `src/ple_arena/interface.py`: the contract every harness implements. Read `docs/interface.md` first.
- `src/ple_arena/testing.py`: offline doubles (a scratch-directory bridge, a scripted model, a fake clock).
- `src/ple_arena/arena/`: ranks harnesses by quality and estimated cost. `python -m ple_arena.arena run --harnesses a,b --model-factory model.json` prints the report. `--model-factory` is a JSON object with `family`, `model`, `params`, and either `endpoint` or `command`. `endpoint` is an http or https URL. `command` is an argv, for example the ws agentjob model command. `--judges` is a JSON object with a `judges` list of those same objects, one per family. `api_key_env` names the environment variable read when a request is sent. `--out DIR` writes `manifest.json` and `report.md` in that directory. `--seed N` sets the run seed, and the default is 0. The manifest and the report record that variable name only. Tests pass a transport and do not call a model service.
- `src/ple_arena/harnesses/<name>/`: one package per harness.
- `suite/`: the synthetic stress suite, ten tasks with deterministic graders.
- `results/`: one results file per harness run.
- `docs/ple-facts.md`: what we know about the competition, with sources.
- `docs/upstream/protocol.md`: the PLE serve protocol, copied from google-research/ple (Apache-2.0).

## Checks

```sh
uv sync --frozen --all-groups
uv run ruff format --check .
uv run ruff check .
uv run ty check
uv run pytest
bash scripts/check-repo-pstack.sh . --require-vendor
```

No test calls a model or the network. Real model runs happen on ws through the runner scripts engineer keeps, never in CI.
