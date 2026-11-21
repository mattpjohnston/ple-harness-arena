# ple-harness-arena

Six agent-harness designs for Google's [Physical-Engineering's Last Exam](https://ple-bench.com) (PLE), built side by side so they can be scored against each other and the best parts fused.

Private until Matt decides otherwise. Nothing here is submitted anywhere.

## Layout

- `src/ple_arena/interface.py`: the contract every harness implements. Read `docs/interface.md` first.
- `src/ple_arena/testing.py`: offline doubles (a scratch-directory bridge, a scripted model, a fake clock).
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
