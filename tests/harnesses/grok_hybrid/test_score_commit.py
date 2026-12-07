from __future__ import annotations

import json
import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_RESULTS = _REPO / "results" / "surge-s2-grok_hybrid.json"
_STALE = "d6db80ba354652c7668640a6dfe5a1c9b7aadc59"
_SHA = re.compile(r"[0-9a-f]{40}")


def test_score_artifact_schema_does_not_need_git_history() -> None:
    payload = json.loads(_RESULTS.read_text(encoding="utf-8"))
    commit = payload["commit"]
    assert isinstance(commit, str)
    assert _SHA.fullmatch(commit)
    assert commit != _STALE
    assert payload["harness"] == "grok_hybrid"
    assert payload["model"] == "scripted"
    tasks = payload["tasks"]
    assert isinstance(tasks, list)
    assert tasks
    scores = [float(row["score"]) for row in tasks]
    assert payload["mean_score"] == round(sum(scores) / len(scores), 6)
    for row in tasks:
        assert isinstance(row["id"], str)
        assert row["error"] is None or isinstance(row["error"], str)
