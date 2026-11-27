from __future__ import annotations

import json
import subprocess
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_RESULTS = _REPO / "results" / "surge-s2-grok_hybrid.json"
_STALE = "d6db80ba354652c7668640a6dfe5a1c9b7aadc59"


def test_score_artifact_names_the_current_harness_tree() -> None:
    payload = json.loads(_RESULTS.read_text(encoding="utf-8"))
    commit = payload["commit"]
    assert isinstance(commit, str)
    assert commit != _STALE
    head = _tree("HEAD")
    named = _tree(commit)
    assert named == head


def _tree(commit: str) -> str:
    result = subprocess.run(
        ["git", "rev-parse", f"{commit}:src/ple_arena/harnesses/grok_hybrid"],
        cwd=_REPO,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()
