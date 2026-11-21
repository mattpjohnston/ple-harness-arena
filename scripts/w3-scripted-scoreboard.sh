#!/usr/bin/env bash
# Regenerate results/w3-scoreboard.md from scripted 20-task runs. No model API.
set -euo pipefail
cd "$(dirname "$0")/.."

names=(
  naive
  tree_search
  dual_check
  time_budget
  diagnostics
  self_critic
  grok_hybrid
  gen2_fusion
)
for name in "${names[@]}"; do
  uv run python -m ple_arena.suite run \
    --harness "$name" \
    --model scripted \
    --out "results/w3-${name}-20.json"
done

PLE_ARENA_GEN2_OFF=critic uv run python -m ple_arena.suite run \
  --harness gen2_fusion \
  --model scripted \
  --out results/w3-gen2_fusion-off-critic-20.json

uv run python -m ple_arena.suite scoreboard
