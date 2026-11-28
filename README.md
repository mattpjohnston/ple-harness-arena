# ple-harness-arena

Six agent-harness designs for Google's [Physical-Engineering's Last Exam](https://ple-bench.com) (PLE), built side by side so they can be scored against each other and the best parts fused.

Private until Matt decides otherwise. Nothing here is submitted anywhere.

## Layout

- `src/ple_arena/interface.py`: the contract every harness implements. Read `docs/interface.md` first.
- `src/ple_arena/testing.py`: offline doubles (a scratch-directory bridge, a scripted model, a fake clock).
- `src/ple_arena/arena/`: ranks harnesses by quality and estimated cost. See [Run the arena on ws](#run-the-arena-on-ws). Tests pass a transport and do not call a model service.
- `src/ple_arena/harnesses/<name>/`: one package per harness.
- `suite/`: the synthetic stress suite, ten tasks with deterministic graders.
- `results/`: one results file per harness run.
- `docs/ple-facts.md`: what we know about the competition, with sources.
- `docs/upstream/protocol.md`: the PLE serve protocol, copied from google-research/ple (Apache-2.0).

## Run the arena on ws

Use this on ws when you want a ranking from real models. CI does not call a model.

Write `model.json` for the candidate model. The object has `family`, `model`, and `params`. `params` is a JSON object. Set exactly one of `command` or `endpoint`. `command` is an argv. On ws, `command` is `["agentjob", "model"]`. `endpoint` is an http or https URL, with no user and no password. `api_key_env` is the name of the environment variable that holds the key. The arena reads that variable when it sends a request. The manifest and the report store the name only.

Write `judges.json` as an object with a `judges` list. Each item has the same fields as the candidate. Give each judge a different `family`.

This is `model.json`.

```json
{
  "family": "candidate",
  "model": "claude-opus-5-5",
  "command": ["agentjob", "model"],
  "params": {"temperature": 0},
  "api_key_env": "MODEL_API_KEY"
}
```

This is `judges.json`.

```json
{
  "judges": [
    {
      "family": "anthropic",
      "model": "claude-opus-5-5",
      "command": ["agentjob", "model"],
      "params": {"temperature": 0},
      "api_key_env": "MODEL_API_KEY"
    },
    {
      "family": "google",
      "model": "gemini-4-argon",
      "endpoint": "https://model.example/v1/chat/completions",
      "params": {"temperature": 0},
      "api_key_env": "JUDGE_API_KEY"
    }
  ]
}
```

Run this from the repo root.

```sh
python -m ple_arena.arena run \
  --harnesses tree_search,dual_check \
  --model-factory model.json \
  --judges judges.json \
  --out results/arena-run \
  --seed 7 \
  --judge-margin 1
```

`--harnesses` lists the harness package names, separated by commas. `--model-factory` is the candidate file. `--judges` is the judges file. `--out` is the directory for `manifest.json` and `report.md`. `--seed` sets the run seed. The default is 0. `--judge-margin` is the vote threshold. The default is 0.

Quality is the sealed rate plus the mean objective. Harnesses whose quality is within `--judge-margin` of the best stay in the vote. The panel abstains when the leading vote count leads the next count by less than `--judge-margin`. A gap equal to the margin still names a winner. At the default margin of 0, a tie is broken by quality, then cost, then name.

On an abstain, `manifest.json` sets `outcome` to `abstain` and `winner` to null. `report.md` says there is no clear winner. The reason line is `The vote margin is below the judge margin.`

The panel does not vote when `--judges` is omitted, or when fewer than two harnesses stay in the vote. `outcome` is then `unjudged`.

`manifest.json` records the config hash, the seed, the harness names, the task ids, the model and judge specs, each task result, the ballots, the outcome, the winner, and the vote margin. `report.md` records the config hash, the seed, a score line per harness, the judges, the judge margin, the vote margin, the outcome, and the reason.

## Checks

```sh
uv sync --frozen --all-groups
uv run ruff format --check .
uv run ruff check .
uv run ty check
uv run pytest
bash scripts/check-repo-pstack.sh . --require-vendor
```

No test calls a model or the network. Real model runs happen on ws through the runner scripts engineer keeps, never in CI. The `arena-smoke` job runs `python -m ple_arena.arena run` twice with seed 7, through a mock transport, and checks that `manifest.json` and `report.md` match byte for byte. That job does not open a socket.
