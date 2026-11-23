# ple-harness-arena

Agent harness designs for Google's [Physical-Engineering's Last Exam](https://ple-bench.com) (PLE). They are scored against each other on a synthetic suite.

The writeup is [docs/writeup.md](docs/writeup.md). It lists the six Wave 1 designs, what `grok_hybrid` and `gen2_fusion` do, the scripted scores, and the known failures.

Private until Matt decides otherwise. Nothing here is submitted anywhere. The licence is Apache-2.0.

## Layout

- `src/ple_arena/interface.py`: the contract every harness implements. Read `docs/interface.md` first.
- `src/ple_arena/testing.py`: offline doubles (a scratch-directory bridge, a scripted model, a fake clock).
- `src/ple_arena/harnesses/<name>/`: one package per harness.
- `suite/`: the synthetic stress suite, twenty tasks with deterministic graders.
- `results/`: one results file per harness run. `results/w3-scoreboard.md` is the scripted 20-task board.
- `docs/ple-facts.md`: what we know about the competition, with sources.
- `docs/upstream/protocol.md`: the PLE serve protocol, copied from google-research/ple (Apache-2.0).

## Scripted scoreboard

Regenerate the board from the synthetic suite. This does not call a model API.

```sh
bash scripts/w3-scripted-scoreboard.sh
```

One harness, then the board:

```sh
uv run python -m ple_arena.suite run --harness gen2_fusion --model scripted --out results/w3-gen2_fusion-20.json
uv run python -m ple_arena.suite scoreboard
```

The critic-off row uses the same harness with one branch skipped.

```sh
PLE_ARENA_GEN2_OFF=critic uv run python -m ple_arena.suite run --harness gen2_fusion --model scripted --out results/w3-gen2_fusion-off-critic-20.json
```

`uv run python -m ple_arena.suite scoreboard` reads every `results/w3-*-20.json` file and writes `results/w3-scoreboard.md` and `results/w3-scoreboard.json`. The file names and the refusal rules are in `docs/interface.md`.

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
