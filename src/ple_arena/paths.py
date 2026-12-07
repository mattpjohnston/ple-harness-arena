from __future__ import annotations

from pathlib import PurePosixPath


def relative_to_workdir(path: str, workdir: str) -> str | None:
    """Workdir-relative posix path, or None when ``path`` leaves ``workdir``."""
    text = path.strip()
    if text == "":
        return None
    candidate = PurePosixPath(text)
    if candidate.is_absolute():
        root = PurePosixPath(_root(workdir))
        if not candidate.is_relative_to(root):
            return None
        relative = candidate.relative_to(root)
    else:
        relative = candidate
    if relative.is_absolute() or any(part == ".." for part in relative.parts):
        return None
    return relative.as_posix() if relative.parts else "."


def _root(workdir: str) -> str:
    root = workdir.strip() or "/app"
    if not root.startswith("/"):
        root = f"/{root}"
    return root.rstrip("/") or "/"
