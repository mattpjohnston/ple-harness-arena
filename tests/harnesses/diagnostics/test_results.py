import importlib.util
import json
from pathlib import Path
from typing import Any

_RESULTS = Path(__file__).resolve().parents[3] / "results" / "w1-diagnostics.json"
_SCRIPT = Path(__file__).with_name("scripted_run.py")


def _build_results(commit: str) -> dict[str, Any]:
    spec = importlib.util.spec_from_file_location("diagnostics_scripted_run", _SCRIPT)
    if spec is None or spec.loader is None:
        msg = "cannot load scripted_run.py"
        raise RuntimeError(msg)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    payload = module.build_results(commit)
    if not isinstance(payload, dict):
        msg = "scripted run did not return an object"
        raise TypeError(msg)
    return payload


def test_results_file_matches_a_scripted_run() -> None:
    saved = json.loads(_RESULTS.read_text())
    fresh = _build_results(str(saved["commit"]))
    assert saved == fresh
    assert saved["harness"] == "diagnostics"
    assert saved["model"] == "scripted"
    assert saved["mean_score"] == 1.0
    tasks = saved["tasks"]
    assert isinstance(tasks, list)
    assert {task["id"] for task in tasks} == {"calculation-memo", "skewed-mesh-gate"}
    for task in tasks:
        assert task["score"] == 1.0
        assert task["hard_constraints_met"] is True
        assert task["error"] is None
        assert task["input_tokens"] > 0
        assert task["output_tokens"] > 0
