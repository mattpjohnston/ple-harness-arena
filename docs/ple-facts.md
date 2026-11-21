# PLE facts

What we know about Physical-Engineering's Last Exam, for the harness agents. Each line carries a tag:

- OBSERVED: read at the named source, with the date.
- UNVERIFIED: a secondary source or an inference that nobody here has confirmed.

Main sources: millionaire's brief of 19 Nov 2026 (`/workspace/millionaire/ple/brief.md` on Matt's bot box, not in this repo), the competition kit github.com/google-research/ple at commit 8320f04 (9 Nov 2026), and the Kaggle pages pulled on 19 Nov 2026. Copies of the kit's protocol and rules pages are in `docs/upstream/`.

## The competition

- Prizes: $250,000 first, $100,000 second, $50,000 third. OBSERVED: ple-bench.com/competition and Kaggle rules, 19 Nov 2026.
- Final submission 5 Jan 2027, 23:59 UTC, as one Kaggle Writeup of up to 2,000 words with the repo URL and a 40-character commit SHA. One submission per team, teams of up to 5. OBSERVED: Kaggle Submission_Requirements and rules, 19 Nov 2026.
- About 55 teams had joined by 19 Nov 2026 12:11 GMT. OBSERVED: Kaggle API teamCount. The count will have moved since.
- The benchmark has 85 tasks: 29 public dev tasks and 56 hidden test tasks (6 structural, 9 civil, 18 electrical, 23 mechanical). OBSERVED: kit README and Kaggle Evaluation tab.

## Task format

- Each task runs in an isolated container with no network. The harness is a WebSocket server in its own container and drives the task through a JSON protocol: `exec` (bash in the task's workdir), `read_file`, `write_file` (10 MB per call, `append` for more) and `http` (only to the task's own MCP servers). It finishes with `done` and a `final_message` that rubric graders read. OBSERVED: `docs/upstream/protocol.md`.
- The first message carries `instruction`, `workdir` (usually `/app`), `limits` and `mcp_servers`. Limits: `agent_timeout_sec` 21600, `exec_timeout_sec` 600, `max_output_bytes` 100,000, `max_write_bytes` 10,000,000. Up to 8 requests in flight. More than 20 malformed frames ends the task. OBSERVED: same.
- Deliverables are files: calculation packages, design reviews, drawings, memos, spreadsheets, IFC models. Prefer formats graders extract directly: .md, .txt, .csv, .json, .docx, .xlsx, .pptx, .pdf. OBSERVED: kit README and protocol section 3.
- MCP servers (documents, spreadsheets, email, CAD) appear on some tasks. A tool catalogue can hold hundreds of tools, about 500 KB. OBSERVED: protocol section 2.
- Grading is per task, 0 to 1: automated checks, an LLM rubric judge, or both. Design tasks score each item as `s = 0.4 p + 0.6 G O'`, where `p` is the fraction of constraints met, `G` is 1 only if every hard constraint holds, and `O'` is the objective's improvement over a naive compliant baseline. Breaking any hard constraint caps the item at 0.4. OBSERVED: `docs/upstream/rules.md`.
- A crash, protocol violation or timeout counts as the task's outcome, but deliverables already written are still graded. OBSERVED: same.

## Time budget

- 6 hours per task (`agent_timeout_sec` 21600). On timeout the evaluator sends `cancel` and keeps the socket open up to 10 seconds for a final `done`. OBSERVED: protocol section 4.
- The egress proxy closes model connections idle for 30 minutes, so stream long calls. OBSERVED: same.
- Hidden runs give each task 2 CPUs, 4 GB RAM and 6 hours, and run the entry 3 times over the 56 tasks. OBSERVED: Kaggle Evaluation tab via millionaire's brief.
- Opus 5.5 averages about 1 hour per task, so most of the budget is spare. UNVERIFIED: millionaire's brief, from the board's numbers.
- Our own rule for harness (c): a complete, valid set of deliverables must exist by 1.5 hours (25% of the budget). This is a design target, not a competition rule.

## Baselines

- ple-bench.com board, hidden 56 tasks, Claude Opus 5.5: 0.486 with OpenHands ($14.87 per task), 0.483 with Claude Code ($17.12), 0.472 with Pi ($13.35). The 7 harnesses on Opus 5.5 span 0.464 to 0.486. Gemini 4 Argon tops out at 0.411 and GLM 5.2 at 0.250. OBSERVED: ple-bench.com/leaderboard, 19 Nov 2026. The grok-burn plan quotes this as 0.465 to 0.486; the board read says 0.464 at the bottom.
- The starter entry (Pi on Opus 5.5) scores a mean of 0.491 on the 29 dev tasks. OBSERVED: computed from its artifacts/manifest.json, 19 Nov 2026.
- On Opus 5.5 the generic harness choice moves the score by only about 0.02. Gains have to come from fixing how agents fail on engineering work. UNVERIFIED: millionaire's reading of the board.
- Failures seen in the starter's dev run: never wrote deliverables (kept re-running an optimiser), stopped early after 22 steps, IFC files that passed the agent's own checks but scored 0 (a missed hard constraint or schema detail), and over 40 "No module named" errors (pdfplumber, pypdf, pandas, pulp, ortools, fitz, PIL, shapely, ifcopenshell) plus missing `free`, `ps` and `unzip`. Task containers ran Python 3.11 and 3.12. OBSERVED: starter trajectories, 19 Nov 2026.

## Ranking

- Stage 1: automated checks (`kit check`, `kit artifacts`), then judges score the writeup out of 100: insight and failure analysis 25, engineering reasoning 25, cross-model generalisability 15, efficiency and scaling 20, clarity with 3 figures 15. The top 100 go through. OBSERVED: Kaggle Evaluation tab via millionaire's brief.
- Stage 2: only entries on the Pareto frontier of score against average cost can win. The 3 highest mean scores among them win. Cost uses Google Cloud Model Garden list prices. Minimum mean 0.138 to qualify. OBSERVED: same.

## Models and tools

- A submitted entry must call one of eight Google-sponsored models: `gemini-4-argon`, `gemini-3.8-flash`, `gemini-3.1-pro-preview`, `claude-opus-5-5`, `gpt-oss-120b`, `glm-5.2`, `gemma-4-26b`, `llama-4-maverick`, each as `google-cloud/<id>`. The harness reads `MODEL_BASE_URL`, `MODEL_API_KEY` and `MODEL_NAME` (plus `OPENAI_*`, and `ANTHROPIC_*` or `GEMINI_*` for those families). The entry holds no keys. OBSERVED: kit docs/models.md.
- Local development may use any model, including our own keys or a self-hosted model; such a run is not accepted as a submission. OBSERVED: kit README. Kaggle staff said on 11 Nov that committed artifacts may come from any model and `model_api` may be switched afterwards. OBSERVED: Kaggle topic 757726. The kit's rules.md says the opposite, and no organiser has ruled. UNVERIFIED which one wins.
- During evaluation the harness may reach only its model's endpoint. No web search, including a provider's own search tools, and no external APIs. OBSERVED: `docs/upstream/rules.md`.
- The build step may install anything under `/opt/harness` with internet access for up to 30 minutes, and `/opt/harness` may be up to 2 GiB packed and 8 GiB unpacked. So offline wheels and tools can ship with the harness. OBSERVED: kit README, limits table.

## Fair play

- Never hard-code answers or detect specific tasks, dev tasks included. Never read graders or reference files at run time. Never read your own `artifacts/` at build or run time. OBSERVED: `docs/upstream/rules.md`.
- Never log, store, publish or share test-task prompts or files. OBSERVED: same.
- The gated Hugging Face dev data may not be redistributed, trained on, or committed. It is not in this repo and must never be. OBSERVED: dataset terms, 19 Nov 2026.

## What this means for the arena

- Everything in this repo is tested on the synthetic suite in `suite/`, which we write ourselves. No real PLE task content goes in git.
- Harness code must not depend on network access beyond one OpenAI-compatible model endpoint, so it can later run behind the egress proxy unchanged.
- Score and cost both matter. Record tokens per task in every results file.
