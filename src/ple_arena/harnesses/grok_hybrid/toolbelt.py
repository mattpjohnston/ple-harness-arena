"""Copy bundled wheels into /tmp and unpack them there.

The wheels are built by `python -m ple_arena.harnesses.grok_hybrid.build_toolbelt`.
Unpacking uses the container Python and the wheel files already written. No index.
"""

from __future__ import annotations

import shlex
from pathlib import Path

from ple_arena.harnesses.grok_hybrid.runtime import write_chunked
from ple_arena.interface import Bridge, TaskMessage

PACKAGES = (
    "pdfplumber",
    "pypdf",
    "openpyxl",
    "python-docx",
    "ezdxf",
    "shapely",
    "pulp",
)
DIST_NAMES = {
    "pdfplumber": "pdfplumber",
    "pypdf": "pypdf",
    "openpyxl": "openpyxl",
    "python-docx": "python_docx",
    "ezdxf": "ezdxf",
    "shapely": "shapely",
    "pulp": "pulp",
}
MIN_WRITE_BYTES = 1_000_000

_ROOT = Path(__file__).resolve().parent / "toolbelt"
_UNPACK = """\
import zipfile
from pathlib import Path

root = Path("/tmp/.toolbelt")
if not any((root / "wheels").glob("*.whl")):
    root = Path("tmp/.toolbelt")
dest = root / "site"
dest.mkdir(parents=True, exist_ok=True)
for wheel in sorted((root / "wheels").glob("*.whl")):
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(dest)
"""
_DEAD_PROXY = (
    "http_proxy=http://127.0.0.1:9 https_proxy=http://127.0.0.1:9 "
    "HTTP_PROXY=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9"
)


def wheel_root() -> Path:
    return _ROOT


async def install_toolbelt(bridge: Bridge, task: TaskMessage) -> bool:
    """Unpack the wheels that match the container Python. False when skipped or failed."""
    limit = task.limits.max_write_bytes
    tag = await _select_tag(bridge, task, limit)
    wheels = _wheels_for(tag) if tag else []
    if tag is None or not wheels:
        await bridge.log(_skip_message(limit, tag))
        return False
    if not await _stage(bridge, task, wheels, limit):
        return False
    await bridge.log(f"toolbelt installed for {tag} under /tmp/.toolbelt/site")
    return True


def import_check_command() -> str:
    modules = "pdfplumber, pypdf, openpyxl, docx, ezdxf, shapely, pulp"
    quoted = shlex.quote(f"import {modules}")
    return f"env {_DEAD_PROXY} PYTHONPATH=/tmp/.toolbelt/site python3 -c {quoted}"


async def _select_tag(bridge: Bridge, task: TaskMessage, limit: int) -> str | None:
    if limit < MIN_WRITE_BYTES:
        return None
    return await _python_tag(bridge, task)


def _skip_message(limit: int, tag: str | None) -> str:
    if limit < MIN_WRITE_BYTES:
        return "toolbelt skipped, write limit below 1 MB"
    if tag is None:
        return "toolbelt skipped, container python version was not read"
    return f"toolbelt skipped, no wheels for {tag}"


async def _stage(bridge: Bridge, task: TaskMessage, wheels: list[Path], limit: int) -> bool:
    for path in wheels:
        if not await write_chunked(bridge, f"/tmp/.toolbelt/wheels/{path.name}", path.read_bytes(), limit):
            await bridge.log(f"toolbelt copy failed for {path.name}")
            return False
    if not await write_chunked(bridge, "/tmp/.toolbelt/unpack.py", _UNPACK.encode(), limit):
        await bridge.log("toolbelt unpack script was not written")
        return False
    result = await bridge.exec(
        f"env {_DEAD_PROXY} python3 /tmp/.toolbelt/unpack.py || python3 tmp/.toolbelt/unpack.py",
        timeout_sec=task.limits.exec_timeout_sec,
    )
    if result.exit_code != 0:
        await bridge.log(f"toolbelt unpack failed: {result.output[-500:]}")
        return False
    return True


def _wheels_for(tag: str) -> list[Path]:
    found: list[Path] = []
    for folder in ("py3", tag):
        directory = _ROOT / folder
        if not directory.is_dir():
            continue
        found.extend(sorted(path for path in directory.glob("*.whl") if path.is_file()))
    return found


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
