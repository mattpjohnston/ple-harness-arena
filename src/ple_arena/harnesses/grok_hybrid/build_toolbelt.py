"""Download pure-Python and manylinux wheels for Python 3.11 and 3.12.

Run from the repo root:

    python3 -m ple_arena.harnesses.grok_hybrid.build_toolbelt

The test suite does not call this. It only unpacks the wheels this step leaves
under `toolbelt/`.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from ple_arena.harnesses.grok_hybrid.toolbelt import DIST_NAMES, PACKAGES, wheel_root

_PLATFORM = "manylinux2014_x86_64"
_TAGS = ("cp311", "cp312")


def main() -> int:
    root = wheel_root()
    with tempfile.TemporaryDirectory(prefix="grok-hybrid-wheels-") as tmp:
        staging = Path(tmp)
        for tag in _TAGS:
            _download(staging / tag, tag)
        _publish(staging, root)
    manifest = _manifest(root)
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    missing = _missing(manifest)
    if missing:
        sys.stderr.write("missing wheels: " + ", ".join(missing) + "\n")
        return 1
    sys.stdout.write(f"wrote {_wheel_count(manifest)} wheels under {root}\n")
    return 0


def _download(dest: Path, tag: str) -> None:
    dest.mkdir(parents=True)
    version = tag.removeprefix("cp")
    command = [
        sys.executable,
        "-m",
        "pip",
        "download",
        "--dest",
        str(dest),
        "--python-version",
        version,
        "--only-binary=:all:",
        "--platform",
        _PLATFORM,
        "--implementation",
        "cp",
        "--abi",
        tag,
        "--abi",
        "none",
        *PACKAGES,
    ]
    subprocess.run(command, check=True)


def _publish(staging: Path, root: Path) -> None:
    if root.exists():
        shutil.rmtree(root)
    (root / "py3").mkdir(parents=True)
    for tag in _TAGS:
        (root / tag).mkdir()
    seen_py3: set[str] = set()
    for tag in _TAGS:
        for path in sorted((staging / tag).glob("*.whl")):
            bucket = _bucket(path.name, tag)
            if bucket == "py3":
                if path.name in seen_py3:
                    continue
                seen_py3.add(path.name)
            shutil.copy2(path, root / bucket / path.name)


def _bucket(name: str, requested: str) -> str:
    if "py3-none-any" in name or "abi3" in name or "py3-none-manylinux" in name:
        return "py3"
    if requested in name:
        return requested
    return "py3"


def _manifest(root: Path) -> dict[str, object]:
    wheels: dict[str, list[str]] = {}
    for folder in ("py3", *_TAGS):
        directory = root / folder
        wheels[folder] = sorted(path.name for path in directory.glob("*.whl"))
    return {"packages": list(PACKAGES), "wheels": wheels}


def _wheel_count(manifest: dict[str, object]) -> int:
    wheels = manifest.get("wheels")
    if not isinstance(wheels, dict):
        return 0
    total = 0
    for names in wheels.values():
        if isinstance(names, list):
            total += len(names)
    return total


def _missing(manifest: dict[str, object]) -> list[str]:
    wheels = manifest["wheels"]
    if not isinstance(wheels, dict):
        return ["manifest"]
    py3 = _names(wheels.get("py3"))
    missing: list[str] = []
    for tag in _TAGS:
        have = py3 | _names(wheels.get(tag))
        for package, dist in DIST_NAMES.items():
            if dist not in have:
                missing.append(f"{tag}:{package}")
    return missing


def _names(files: object) -> set[str]:
    if not isinstance(files, list):
        return set()
    return {str(name).split("-", 1)[0] for name in files}


if __name__ == "__main__":
    raise SystemExit(main())
