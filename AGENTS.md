# ple-harness-arena

Python 3.12, uv, ruff, ty, pytest. Read `docs/interface.md` and `docs/ple-facts.md` before writing code.

## Repo rules

- Every harness implements `ple_arena.interface.Harness` and lives in `src/ple_arena/harnesses/<name>/`. Change `interface.py` only in its own PR.
- Tests never call a model or the network. Use `ScriptedModel`, `FakeClock` and `LocalBridge` from `ple_arena.testing`. Real model runs happen on ws only.
- No spend. Never call a paid API, never add an API key, never read or print a credential or token file.
- Never commit PLE task content: no Hugging Face dev data, no hidden-task prompts, no graders or artifacts from the real benchmark. The suite in `suite/` is synthetic and written here.
- A harness never reads graders or reference answers, at test time or run time. No task fingerprinting.
- Nothing is submitted, posted or published from this repo. Kaggle and ple-bench.com are Matt's to touch.
- Each harness PR adds a results file under `results/` from a scripted suite run.
- One branch and one draft PR per job. Never push to main. Never force-push. No GitHub comments. Don't merge.

## Checks

```sh
uv sync --frozen --all-groups
uv run ruff format --check .
uv run ruff check .
uv run ty check
uv run pytest
bash scripts/check-repo-pstack.sh . --require-vendor
```

## How to work

pstack first (poteto-mode, its skills and principles), the craft skills add domain detail inside it, and the repo's AGENTS.md wins over both. Load only the craft skill a task needs: frontend-craft for UI, ts-backend-craft and service-craft for Workers, routes, webhooks, queues and Stripe, sql-craft for schema and data. Load modern-web-guidance at the start of any HTML, CSS or client JS work, and follow its search and retrieve steps before writing that code. Load the matching official Cloudflare skill for Workers or platform work, and use the cloudflare skill when the product is not obvious. Those official skills live in `.agents/skills/` (linked from `.cursor/skills/`) and are refreshed from upstream main by `.cursor/sync-pstack.sh`, not pinned. Fix the root cause even when it's more invasive. Don't patch the symptom: a bandaid gets copied by the next agent (poteto, 14 Nov 2026, https://x.com/poteto/status/2121646643124809848). Don't add extra layers or abstractions; every changed line traces to the task. A bandaid needs a stated reason in the PR plus a follow-up issue. One supported way to do each task; delete old ways and dead code before adding. Take API details from official Cloudflare and Stripe docs, never memory. Don't upgrade tools during unrelated work.

Run the unslop skill on README, docs, PR titles and bodies, commit messages, site copy, emails and any other prose before committing or opening the PR.

- Never run a fast model. Every subagent or Task runs on the parent model (omit `model`, or `inherit-parent`), as `.cursor/rules/pstack-models.mdc` sets. Never pass a slug ending in `-fast`, whatever a skill or playbook default says. Only Matt changes this.
- swarm, arena, interrogate, reflect and the orchestrate and autopilot playbooks are allowed (Matt, 18 Nov 2026 00:03 GMT, dr eggbot chat, word for word: "yes, lift the heavy skills ban, keep the subagent cap"). poteto-mode picks them itself when the task needs them; don't strip them from its plan. No count cap of our own (Matt, 19 Nov 2026 18:49 GMT, factory chat, picked: "use pstack's own default cap"): pstack sets no fixed number, so swarm, arena and the rest size their own fan-out. Still default to one agent and fan out only for truly independent parts (standard.md, "One agent by default"), and spawn nothing new once the 5-hour usage window is 80% used. Only Matt changes this line.

## Tooling

Copy the matching configs from `tooling/<language>/` in mattpjohnston/repo-seed. Warnings are errors in CI.

- TypeScript: oxc (oxfmt + oxlint, type-aware) and strict `tsc` (`strict`, `noUncheckedIndexedAccess`, `exactOptionalPropertyTypes`, `noImplicitOverride`, `noFallthroughCasesInSwitch`). Add `noImplicitReturns`, `noPropertyAccessFromIndexSignature` and `verbatimModuleSyntax` as repo-rules already requires.
- Python: uv, ruff (format + lint, broad rule set) and ty (strict), all in CI.
- Rust: rustfmt, clippy `-D warnings` with pedantic, cargo deny.
- Go: gofmt/gofumpt, golangci-lint (strict set), go vet.
- C/C++: clang-format, clang-tidy with warnings as errors, `-Wall -Wextra -Werror`, and sanitizers in tests.
