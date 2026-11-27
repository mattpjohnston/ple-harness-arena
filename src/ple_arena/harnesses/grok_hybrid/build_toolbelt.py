"""Download the pinned solver wheels during the /opt/harness image build.

Run from the repo root, with network, on x86_64:

    python3 -m ple_arena.harnesses.grok_hybrid.build_toolbelt

The test suite does not call this and does not need the downloaded files.
`pins.json` is the list of versions, SHA-256 digests, and Python tags.
"""

from __future__ import annotations

import hashlib
import json
import platform
import sys
import urllib.request
from pathlib import Path

from ple_arena.harnesses.grok_hybrid.toolbelt import load_pins, wheel_root


def main() -> int:
    pins = load_pins()
    expected = pins.get("platform_machine")
    machine = platform.machine()
    if machine != expected:
        sys.stderr.write(f"refusing to build wheels on {machine}, pins require {expected}\n")
        return 1
    wheels = pins.get("wheels")
    if not isinstance(wheels, list):
        sys.stderr.write("pins.json has no wheels list\n")
        return 1
    root = wheel_root()
    root.mkdir(parents=True, exist_ok=True)
    for item in wheels:
        if not isinstance(item, dict):
            sys.stderr.write("pin entry is not an object\n")
            return 1
        if _download(root, item) != 0:
            return 1
    sys.stdout.write(f"wrote {len(wheels)} wheels under {root}\n")
    return 0


def _download(root: Path, item: dict[str, object]) -> int:
    filename = item.get("filename")
    url = item.get("url")
    digest = item.get("sha256")
    if not isinstance(filename, str) or not isinstance(url, str) or not isinstance(digest, str):
        sys.stderr.write("pin entry needs filename, url, and sha256\n")
        return 1
    try:
        with urllib.request.urlopen(url, timeout=120) as response:
            data = response.read()
    except OSError as exc:
        sys.stderr.write(f"download failed for {filename}: {exc}\n")
        return 1
    got = hashlib.sha256(data).hexdigest()
    if got != digest:
        sys.stderr.write(f"sha256 mismatch for {filename}\n")
        return 1
    (root / filename).write_bytes(data)
    text = json.dumps({"filename": filename, "sha256": got})
    sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
