from __future__ import annotations

import re
import sys
from pathlib import Path

_SHA = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$")
_PYTHON_312 = re.compile(r"""python-version:\s*["']?3\.12["']?\s*$""")


def findings_in_source(source: str, *, path: str) -> list[str]:
    lines = source.splitlines()
    found: list[str] = []
    saw_setup_uv = False
    for index, line in enumerate(lines):
        ref = _uses_ref(line)
        if ref is None:
            continue
        if not _SHA.fullmatch(ref):
            found.append(
                f"{path}:{index + 1}: {ref} is a floating action tag. "
                "Pin uses: to the 40-character commit that tag resolves to."
            )
        if "setup-uv@" not in ref:
            continue
        saw_setup_uv = True
        if not any(_PYTHON_312.search(item.strip()) for item in _step_block(lines, index)):
            found.append(
                f'{path}:{index + 1}: setup-uv has no python-version: "3.12". '
                "ubuntu-latest does not stay on 3.12, and the cp312 wheels need that interpreter. "
                'Set python-version: "3.12" on this step.'
            )
    if not saw_setup_uv:
        found.append(
            f'{path}:1: missing astral-sh/setup-uv. Install uv with python-version: "3.12" pinned to a commit SHA.'
        )
    return found


def findings_in_tree(root: Path) -> list[str]:
    workflow = root / ".github" / "workflows" / "ci.yml"
    if not workflow.is_file():
        return [f"{workflow}: missing. Pin actions to commit SHAs and Python to 3.12 in this file."]
    return findings_in_source(workflow.read_text(encoding="utf-8"), path=str(workflow))


def _uses_ref(line: str) -> str | None:
    stripped = line.strip()
    if not stripped.startswith("uses:"):
        return None
    rest = stripped[len("uses:") :].strip()
    if rest == "":
        return None
    return rest.split()[0].strip("'\"")


def _step_block(lines: list[str], uses_index: int) -> list[str]:
    uses_line = lines[uses_index]
    indent = len(uses_line) - len(uses_line.lstrip(" "))
    block: list[str] = []
    for line in lines[uses_index + 1 :]:
        if line.strip() == "":
            continue
        current = len(line) - len(line.lstrip(" "))
        if current < indent or (current == indent and line.lstrip().startswith("- ")):
            break
        block.append(line)
    return block


def main() -> None:
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
    found = findings_in_tree(root)
    if found:
        sys.stdout.write("\n".join(found) + "\n")
        raise SystemExit(1)
    sys.stdout.write(f"PASS {root}\n")


if __name__ == "__main__":
    main()
