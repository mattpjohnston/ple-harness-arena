"""Stage solver wheels into the task container.

/opt/harness and /app are separate containers. A library installed for the
harness does not import inside /app. Wheels are written under `.wheels` with
`write_file`, and only when the instruction asks for a solver the task may use.
The wheel bytes are downloaded by `build_toolbelt` during the image build.
They are not stored in git.
"""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

from ple_arena.harnesses.grok_hybrid.runtime import (
    DIAGNOSTIC_STOP_MARGIN_SEC,
    out_of_time,
    write_chunked,
)
from ple_arena.interface import Bridge, Clock, TaskMessage

SOLVER_PACKAGES = ("pulp", "shapely", "pypdf", "openpyxl")
PACKAGES = SOLVER_PACKAGES

_CUES = (
    (
        "pulp",
        re.compile(
            r"(?i)(?<!wood )\bpulp\b|\blinear programs?\b|\binteger programs?\b|"
            r"\b(?:linear|integer)\s+programming\b|\bmixed[- ]integer\b|\bilp\b|\bmip\b|\blp\b"
        ),
    ),
    ("shapely", re.compile(r"(?i)\bshapely\b|\bpolygons?\b|\bmultipolygons?\b|\blinestrings?\b")),
    ("pypdf", re.compile(r"(?i)\bpypdf\b|\.pdf\b")),
    ("openpyxl", re.compile(r"(?i)\bopenpyxl\b|\.xlsx\b")),
)
_SENTENCE = re.compile(r"(?<=[.!?])(?:\s+|$)|\n+")
_MISSING_MODULE = re.compile(r"No module named ['\"]([^'\"]+)['\"]")

_ROOT = Path(__file__).resolve().parent / "toolbelt"
_PINS = _ROOT / "pins.json"
_UNPACK = """\
import sys
import zipfile
from pathlib import Path

dest = Path(".wheels/site")
dest.mkdir(parents=True, exist_ok=True)
done = Path(".wheels/unpacked")
done.mkdir(parents=True, exist_ok=True)
for name in sys.argv[1:]:
    marker = done / Path(name).name
    if marker.is_file():
        continue
    with zipfile.ZipFile(Path(".wheels") / marker.name) as archive:
        archive.extractall(dest)
    marker.write_bytes(b"ok\\n")
"""
_DEAD_PROXY = (
    "http_proxy=http://127.0.0.1:9 https_proxy=http://127.0.0.1:9 "
    "HTTP_PROXY=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9"
)


def wheel_root() -> Path:
    return _ROOT


def load_pins() -> dict[str, object]:
    return json.loads(_PINS.read_text(encoding="utf-8"))


def missing_solver_wheels() -> list[str]:
    pins = load_pins()
    gaps: list[str] = []
    if pins.get("platform_machine") != "x86_64":
        gaps.append("platform")
    wheels = pins.get("wheels")
    if not isinstance(wheels, list):
        return ["pins"]
    for tag in ("cp311", "cp312"):
        for package in SOLVER_PACKAGES:
            chosen = wheels_for(tag, (package,))
            dists = {str(item["dist"]) for item in chosen}
            if package not in dists:
                gaps.append(f"{tag}:{package}")
                continue
            for item in chosen:
                digest = str(item.get("sha256", ""))
                if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
                    gaps.append(f"{item.get('dist')}:sha256")
                requires = item.get("requires")
                if not isinstance(requires, list):
                    gaps.append(f"{item.get('dist')}:requires")
                    continue
                for required in requires:
                    if str(required) not in dists:
                        gaps.append(f"{tag}:{required}")
    for item in wheels:
        if isinstance(item, dict) and item.get("dist") == "pulp" and not str(item.get("version", "")).startswith("3."):
            gaps.append(str(item.get("filename")))
    return gaps


def packages_needed(instruction: str) -> tuple[str, ...]:
    return tuple(name for name, pattern in _CUES if pattern.search(instruction) and not _forbidden(instruction, name))


def wheels_for(tag: str, packages: tuple[str, ...]) -> list[dict[str, object]]:
    pins = load_pins()
    raw = pins.get("wheels")
    if not isinstance(raw, list):
        return []
    by_dist: dict[str, dict[str, object]] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        pythons = item.get("python")
        if not isinstance(pythons, list) or tag not in pythons:
            continue
        dist = item.get("dist")
        if isinstance(dist, str):
            by_dist[dist] = item
    chosen: list[dict[str, object]] = []
    seen: set[str] = set()

    def add(dist: str) -> None:
        if dist in seen:
            return
        item = by_dist.get(dist)
        if item is None:
            return
        seen.add(dist)
        requires = item.get("requires")
        if isinstance(requires, list):
            for required in requires:
                if isinstance(required, str):
                    add(required)
        chosen.append(item)

    for package in packages:
        add(package)
    return chosen


async def stage_solver_wheels(bridge: Bridge, task: TaskMessage, clock: Clock) -> bool:
    return await stage_named_packages(bridge, task, clock, packages_needed(task.instruction))


async def stage_named_packages(bridge: Bridge, task: TaskMessage, clock: Clock, packages: tuple[str, ...]) -> bool:
    prepared = await _prepare_stage(bridge, task, clock, packages)
    if isinstance(prepared, str):
        if prepared:
            await bridge.log(prepared)
        return False
    files, timeout_sec = prepared
    if not await _stage(bridge, task, files, timeout_sec):
        return False
    await bridge.log("solver wheels installed under .wheels/site")
    return True


def missing_solver_module(output: str) -> str | None:
    if "ModuleNotFoundError" not in output:
        return None
    match = _MISSING_MODULE.search(output)
    if match is None:
        return None
    name = match.group(1).split(".", 1)[0]
    if name in SOLVER_PACKAGES:
        return name
    return None


async def _prepare_stage(
    bridge: Bridge, task: TaskMessage, clock: Clock, packages: tuple[str, ...]
) -> tuple[list[Path], int] | str:
    timeout_sec = _timeout(clock, task)
    if not packages:
        return ""
    if out_of_time(clock, DIAGNOSTIC_STOP_MARGIN_SEC) or timeout_sec is None:
        return "solver wheels skipped, not enough time"
    identity = await _python_identity(bridge, task)
    if identity is None:
        return "solver wheels skipped, container python was not read"
    tag, machine = identity
    chosen = wheels_for(tag, packages)
    blocked = _blocked(tag, machine, packages, chosen)
    if blocked is not None:
        return blocked
    files = [_ROOT / str(item["filename"]) for item in chosen]
    missing = next((path.name for path in files if not path.is_file()), None)
    if missing is not None:
        return f"solver wheel {missing} is not in the image"
    return files, timeout_sec


def _blocked(tag: str, machine: str, packages: tuple[str, ...], chosen: list[dict[str, object]]) -> str | None:
    dists = {str(item["dist"]) for item in chosen}
    if any(package not in dists for package in packages):
        return f"solver wheels skipped, no pins for {tag}"
    if machine != "x86_64" and any("manylinux" in str(item["filename"]) for item in chosen):
        return f"solver wheels skipped, {machine} is not x86_64"
    return None


def task_import_command(modules: str) -> str:
    names = [part.strip() for part in modules.split(",") if part.strip()]
    checks = "\n".join(
        "\n".join(
            (
                f"import {name}",
                f"path = pathlib.Path({name}.__file__).resolve()",
                "if not path.is_relative_to(site):",
                "    raise SystemExit(str(path))",
            )
        )
        for name in names
    )
    code = "\n".join(
        (
            "import pathlib, sys",
            "site = pathlib.Path('.wheels/site').resolve()",
            "sys.path.insert(0, str(site))",
            checks,
        )
    )
    return f"env {_DEAD_PROXY} python3 -S -c {shlex.quote(code)}"


def import_check_command() -> str:
    return task_import_command("pypdf, openpyxl, shapely, pulp")


def _forbidden(instruction: str, name: str) -> bool:
    pkg = re.escape(name)
    ban = re.compile(
        rf"(?i)(?:do not|don't|must not|cannot|can't)\s+"
        rf"(?:(?:import|use|install)\b[^,;\n]*?\b{pkg}\b|"
        rf"(?:read|build|run|solve|parse|open|write)\b[^,;\n]*?\bwith\s+{pkg}\b)"
        rf"|\b{pkg}\b[^,;\n]*?\bnot installed\b"
        rf"|without\s+(?:using\s+|importing\s+)?(?:that\s+module|{pkg})\b"
    )
    named = re.compile(rf"(?i)\b{pkg}\b")
    return any(
        named.search(sentence) and ban.search(sentence) for sentence in _SENTENCE.split(instruction) if sentence.strip()
    )


async def _stage(bridge: Bridge, task: TaskMessage, wheels: list[Path], timeout_sec: int) -> bool:
    limit = task.limits.max_write_bytes
    for path in wheels:
        if not await write_chunked(bridge, f".wheels/{path.name}", path.read_bytes(), limit):
            await bridge.log(f"solver wheel copy failed for {path.name}")
            return False
    if not await write_chunked(bridge, ".wheels/unpack.py", _UNPACK.encode(), limit):
        await bridge.log("solver wheel unpack script was not written")
        return False
    names = " ".join(shlex.quote(path.name) for path in wheels)
    result = await bridge.exec(f"env {_DEAD_PROXY} python3 .wheels/unpack.py {names}", timeout_sec=timeout_sec)
    if result.exit_code != 0:
        await bridge.log(f"solver wheel unpack failed: {result.output[-500:]}")
        return False
    return True


def _timeout(clock: Clock, task: TaskMessage) -> int | None:
    cap = task.limits.exec_timeout_sec
    left = clock.remaining()
    if left is None:
        return cap
    usable = int(left - DIAGNOSTIC_STOP_MARGIN_SEC)
    if usable < 1:
        return None
    return min(cap, usable)


async def _python_identity(bridge: Bridge, task: TaskMessage) -> tuple[str, str] | None:
    timeout = min(30, task.limits.exec_timeout_sec)
    result = await bridge.exec(
        "python3 -c 'import platform, sys; print(sys.version_info[0], sys.version_info[1], platform.machine())'",
        timeout_sec=timeout,
    )
    if result.exit_code != 0:
        return None
    parts = result.output.split()
    if len(parts) < 3 or parts[0] != "3" or parts[1] not in {"11", "12"}:
        return None
    return f"cp3{parts[1]}", parts[2]
