# Results

One JSON file per suite run, in the format `docs/interface.md` sets out. Scripted runs come from CI-safe fixtures. Runs on a real model come from ws and say which model and judge they used.

`w3-scoreboard.md` and `w3-scoreboard.json` are the scripted 20-task board. Each `w3-<name>-20.json` file is one harness on all 20 tasks. Regenerate them with `bash scripts/w3-scripted-scoreboard.sh` from the repo root.
