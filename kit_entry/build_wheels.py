from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import platform
import re
import sys
import urllib.request
from pathlib import Path
from typing import cast

_PINS = Path(__file__).resolve().parent / "pins.json"
_DEFAULT_DEST = Path("/opt/harness/wheels")
_LEGACY_GLIBC = (
    ("manylinux2014", (2, 17)),
    ("manylinux2010", (2, 12)),
    ("manylinux1", (2, 5)),
)


def required_glibc(filename: str) -> tuple[int, int] | None:
    found: list[tuple[int, int]] = []
    for match in re.finditer(r"manylinux_2_(\d+)", filename):
        found.append((2, int(match.group(1))))
    for name, version in _LEGACY_GLIBC:
        if re.search(rf"{name}(?:_|\.)", filename):
            found.append(version)
    if not found:
        return None
    return max(found)


def glibc_ceiling(value: object) -> tuple[int, int] | None:
    if not isinstance(value, str):
        return None
    major, dot, minor = value.partition(".")
    if not dot or not major.isdigit() or not minor.isdigit():
        return None
    return int(major), int(minor)


def unfit_wheel(filename: str, ceiling: tuple[int, int]) -> str | None:
    need = required_glibc(filename)
    if need is None or need <= ceiling:
        return None
    have = f"{ceiling[0]}.{ceiling[1]}"
    want = f"{need[0]}.{need[1]}"
    return f"{filename} needs glibc {want}, pins allow {have}"


def audit_pins(loaded: dict[str, object]) -> str | None:
    ceiling = glibc_ceiling(loaded.get("glibc_max"))
    if ceiling is None:
        return "pins.json glibc_max must be major.minor"
    wheels = loaded.get("wheels")
    if not isinstance(wheels, list):
        return "pins.json has no wheels list"
    for item in wheels:
        if not isinstance(item, dict):
            return "pin entry is not an object"
        filename = item.get("filename")
        if not isinstance(filename, str):
            return "pin entry needs a filename"
        reason = unfit_wheel(filename, ceiling)
        if reason is not None:
            return reason
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Download pinned solver wheels.")
    parser.add_argument("--dest", type=Path, default=_DEFAULT_DEST)
    args = parser.parse_args(argv)
    loaded: object = json.loads(_PINS.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        sys.stderr.write("pins.json is not an object\n")
        return 1
    expected = loaded.get("platform_machine")
    machine = platform.machine()
    if machine != expected:
        sys.stderr.write(f"refusing to build wheels on {machine}, pins require {expected}\n")
        return 1
    reason = audit_pins(loaded)
    if reason is not None:
        sys.stderr.write(f"{reason}\n")
        return 1
    wheels = cast(list[object], loaded.get("wheels"))
    dest: Path = args.dest
    dest.mkdir(parents=True, exist_ok=True)
    total = 0
    for item in wheels:
        if not isinstance(item, dict):
            sys.stderr.write("pin entry is not an object\n")
            return 1
        size = _place(dest, item)
        if size < 0:
            return 1
        total += size
    sys.stdout.write(f"wheels {len(wheels)} bytes {total}\n")
    return 0


def _place(dest: Path, item: dict[str, object]) -> int:
    filename = item.get("filename")
    url = item.get("url")
    digest = item.get("sha256")
    if not isinstance(filename, str) or not isinstance(url, str) or not isinstance(digest, str):
        sys.stderr.write("pin entry needs filename, url, and sha256\n")
        return -1
    if Path(filename).name != filename or not filename.endswith(".whl"):
        sys.stderr.write(f"refusing filename {filename}\n")
        return -1
    target = dest / filename
    if target.is_file() and hmac.compare_digest(_hash(target), digest):
        sys.stdout.write(f"kept {filename}\n")
        return target.stat().st_size
    try:
        with urllib.request.urlopen(url, timeout=180) as response:
            data = response.read()
    except OSError as exc:
        sys.stderr.write(f"download failed for {filename}: {exc}\n")
        return -1
    if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), digest):
        sys.stderr.write(f"sha256 mismatch for {filename}\n")
        return -1
    partial = dest / f"{filename}.partial"
    partial.write_bytes(data)
    partial.replace(target)
    sys.stdout.write(f"wrote {filename}\n")
    return len(data)


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


if __name__ == "__main__":
    raise SystemExit(main())
