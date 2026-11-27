"""Stage solver wheels into the task container.

/opt/harness and /app are separate containers. A library installed for the
harness does not import inside /app. Wheels are written under `.wheels` with
`write_file`, and only when the instruction names a solver package.
"""

from __future__ import annotations

import re
import shlex
import zipfile
from pathlib import Path

from ple_arena.harnesses.grok_hybrid.runtime import write_chunked
from ple_arena.interface import Bridge, TaskMessage

SOLVER_PACKAGES = ("pulp", "shapely", "pypdf", "openpyxl")
PACKAGES = SOLVER_PACKAGES
# PuLP 4 is the cp312 manylinux wheel. Its import pulls orloge, which pulls
# cpsat-logutils and pydantic. orloge requires Python 3.12, so cp311 keeps the
# pure PuLP 3 wheel and does not receive that chain.
_PULP_CP312 = (
    "pulp",
    "orloge",
    "cpsat_logutils",
    "pydantic",
    "pydantic_core",
    "annotated_types",
    "typing_extensions",
    "typing_inspection",
)
_DEPENDENCIES = {
    "shapely": ("shapely", "numpy"),
    "pypdf": ("pypdf",),
    "openpyxl": ("openpyxl", "et_xmlfile"),
}
_NEEDS = (
    ("pulp", re.compile(r"\bpulp\b", re.IGNORECASE)),
    ("shapely", re.compile(r"\bshapely\b", re.IGNORECASE)),
    ("pypdf", re.compile(r"\bpypdf\b|\.pdf\b", re.IGNORECASE)),
    ("openpyxl", re.compile(r"\bopenpyxl\b", re.IGNORECASE)),
)

_ROOT = Path(__file__).resolve().parent / "toolbelt"
_UNPACK = """\
import zipfile
from pathlib import Path

dest = Path(".wheels/site")
dest.mkdir(parents=True, exist_ok=True)
for wheel in sorted(Path(".wheels").glob("*.whl")):
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(dest)
"""
_DEAD_PROXY = (
    "http_proxy=http://127.0.0.1:9 https_proxy=http://127.0.0.1:9 "
    "HTTP_PROXY=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9"
)


def wheel_root() -> Path:
    return _ROOT


def missing_solver_wheels() -> list[str]:
    gaps: list[str] = []
    for tag in ("cp311", "cp312"):
        wheels = _wheels_for(tag, SOLVER_PACKAGES)
        have = {path.name.split("-", 1)[0].lower() for path in wheels}
        if not wheels:
            gaps.append(tag)
            continue
        for path in wheels:
            for dep in _runtime_requires(path):
                if dep not in have:
                    gaps.append(f"{tag}:{dep}")
    return gaps


def packages_needed(instruction: str) -> tuple[str, ...]:
    return tuple(name for name, pattern in _NEEDS if pattern.search(instruction))


async def stage_solver_wheels(bridge: Bridge, task: TaskMessage) -> bool:
    packages = packages_needed(task.instruction)
    if not packages:
        return False
    limit = task.limits.max_write_bytes
    tag = await _python_tag(bridge, task)
    wheels = _wheels_for(tag, packages) if tag else []
    if tag is None or not wheels:
        await bridge.log(_skip_message(tag))
        return False
    if not await _stage(bridge, task, wheels, limit):
        return False
    await bridge.log(f"solver wheels installed for {tag} under .wheels/site")
    return True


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


def _skip_message(tag: str | None) -> str:
    if tag is None:
        return "solver wheels skipped, container python version was not read"
    return f"solver wheels skipped, no wheels for {tag}"


async def _stage(bridge: Bridge, task: TaskMessage, wheels: list[Path], limit: int) -> bool:
    for path in wheels:
        if not await write_chunked(bridge, f".wheels/{path.name}", path.read_bytes(), limit):
            await bridge.log(f"solver wheel copy failed for {path.name}")
            return False
    if not await write_chunked(bridge, ".wheels/unpack.py", _UNPACK.encode(), limit):
        await bridge.log("solver wheel unpack script was not written")
        return False
    result = await bridge.exec(
        f"env {_DEAD_PROXY} python3 .wheels/unpack.py",
        timeout_sec=task.limits.exec_timeout_sec,
    )
    if result.exit_code != 0:
        await bridge.log(f"solver wheel unpack failed: {result.output[-500:]}")
        return False
    return True


def _wheels_for(tag: str, packages: tuple[str, ...]) -> list[Path]:
    found: list[Path] = []
    seen: set[str] = set()
    for package in packages:
        for dist in _dists_for(tag, package):
            path = _pick_wheel(tag, dist)
            if path is None or path.name in seen:
                continue
            seen.add(path.name)
            found.append(path)
    return found


def _runtime_requires(path: Path) -> set[str]:
    with zipfile.ZipFile(path) as archive:
        meta = next(name for name in archive.namelist() if name.endswith("/METADATA") or name == "METADATA")
        text = archive.read(meta).decode()
    required: set[str] = set()
    for line in text.splitlines():
        if not line.startswith("Requires-Dist:"):
            continue
        spec = line.split(":", 1)[1].strip()
        if ";" in spec:
            continue
        name = re.split(r"[<>=!~\[]", spec, maxsplit=1)[0].strip()
        if name:
            required.add(name.replace("-", "_").lower())
    return required


def _dists_for(tag: str, package: str) -> tuple[str, ...]:
    if package == "pulp":
        return _PULP_CP312 if tag == "cp312" else ("pulp",)
    return _DEPENDENCIES[package]


def _pick_wheel(tag: str, dist: str) -> Path | None:
    specific = _match(_ROOT / tag, dist)
    if specific is not None:
        return specific
    return _match(_ROOT / "py3", dist)


def _match(directory: Path, dist: str) -> Path | None:
    if not directory.is_dir():
        return None
    hits = sorted(path for path in directory.glob(f"{dist}-*.whl") if path.is_file())
    return hits[0] if hits else None


async def _python_tag(bridge: Bridge, task: TaskMessage) -> str | None:
    result = await bridge.exec(
        "python3 -c 'import sys; print(sys.version_info[0], sys.version_info[1])'",
        timeout_sec=min(30, task.limits.exec_timeout_sec),
    )
    if result.exit_code != 0:
        return None
    parts = result.output.split()
    if len(parts) < 2 or parts[0] != "3" or parts[1] not in {"11", "12"}:
        return None
    return f"cp3{parts[1]}"
