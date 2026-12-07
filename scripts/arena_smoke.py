from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

_SEED = "7"
_ENDPOINT = "http://127.0.0.1:9/v1/chat/completions"
_ROOT = Path(__file__).resolve().parents[1]
_BOOTSTRAP = _ROOT / "scripts" / "arena_smoke_bootstrap.py"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="arena-smoke-") as tmp:
        root = Path(tmp)
        _write_suite(root / "suite")
        _write_json(root / "model.json", _spec("candidate-model", "candidate"))
        _write_json(root / "judges.json", {"judges": [_spec("model-a", "family-a"), _spec("model-b", "family-b")]})
        bootstrap = root / "bootstrap"
        bootstrap.mkdir()
        shutil.copyfile(_BOOTSTRAP, bootstrap / "sitecustomize.py")
        marker = root / "live-call"
        first = root / "one"
        second = root / "two"
        _run(root, first, bootstrap, marker)
        _run(root, second, bootstrap, marker)
        if marker.exists():
            raise SystemExit("arena smoke opened a socket or called urlopen")
        _assert_pair(first, second)
    sys.stderr.write("arena smoke ok\n")
    return 0


def _run(root: Path, out: Path, bootstrap: Path, marker: Path) -> None:
    argv = [
        sys.executable,
        "-m",
        "ple_arena.arena",
        "run",
        "--harnesses",
        "left,right",
        "--model-factory",
        str(root / "model.json"),
        "--judges",
        str(root / "judges.json"),
        "--suite",
        str(root / "suite"),
        "--out",
        str(out),
        "--seed",
        _SEED,
        "--judge-margin",
        "0",
    ]
    sys.stderr.write(" ".join(argv) + "\n")
    env = os.environ.copy()
    env["ARENA_SMOKE_NET_MARKER"] = str(marker)
    previous = env.get("PYTHONPATH", "")
    prefix = str(bootstrap)
    env["PYTHONPATH"] = prefix if previous == "" else prefix + os.pathsep + previous
    env.pop("MODEL_API_KEY", None)
    env.pop("JUDGE_API_KEY", None)
    completed = subprocess.run(argv, check=False, env=env)
    if completed.returncode != 0:
        raise SystemExit(f"arena run exited {completed.returncode}")


def _assert_pair(first: Path, second: Path) -> None:
    manifest = _read(first / "manifest.json")
    report = _read(first / "report.md")
    if manifest != _read(second / "manifest.json"):
        raise SystemExit("manifest.json differed across same-seed runs")
    if report != _read(second / "report.md"):
        raise SystemExit("report.md differed across same-seed runs")
    parsed = json.loads(manifest)
    if parsed["seed"] != 7 or parsed["outcome"] != "winner" or parsed["winner"] != "right":
        raise SystemExit("arena smoke manifest did not record the canned winner")
    text = manifest.decode() + report.decode()
    if "Bearer" in text or "Authorization" in text:
        raise SystemExit("arena smoke wrote a credential")


def _read(path: Path) -> bytes:
    if not path.is_file():
        raise SystemExit(f"arena smoke did not write {path.name}")
    data = path.read_bytes()
    if data == b"":
        raise SystemExit(f"arena smoke wrote an empty {path.name}")
    return data


def _write_suite(suite: Path) -> None:
    task = suite / "tasks" / "smoke-job"
    task.mkdir(parents=True)
    _write_json(
        task / "task.json",
        {"id": "smoke-job", "instruction": "Write one line.", "limits": {"agent_timeout_sec": 30}},
    )
    (task / "grader.py").write_text(
        "def grade(workdir):\n"
        "    del workdir\n"
        "\n"
        "    class Grade:\n"
        "        sealed = True\n"
        "        objective = 1.0\n"
        "\n"
        "    return Grade()\n",
        encoding="utf-8",
    )


def _spec(model: str, family: str) -> dict[str, Any]:
    return {
        "family": family,
        "model": model,
        "endpoint": _ENDPOINT,
        "params": {"temperature": 0},
        "api_key_env": "MODEL_API_KEY",
    }


def _write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
