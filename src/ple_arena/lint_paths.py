from __future__ import annotations

import ast
import sys
from pathlib import Path

_APP_PREFIXES = ("/app/", "/app")


def findings_in_source(source: str, *, path: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"{path}:{exc.lineno or 1}: {exc.msg}. Fix the syntax, then rerun this check."]
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _strips_hardcoded_app_prefix(node):
            found.append(
                f"{path}:{node.lineno}: strips the literal /app prefix. "
                "Pass the absolute path to the bridge. "
                "LocalBridge resolves it with ple_arena.paths.relative_to_workdir(path, task.workdir)."
            )
        elif isinstance(node, ast.Subscript) and _drops_first_path_component(node):
            found.append(
                f"{path}:{node.lineno}: drops the first path component with parts[1:]. "
                "Call ple_arena.paths.relative_to_workdir(path, workdir) "
                "so a workdir other than /app is the prefix that gets removed."
            )
    return found


def findings_in_tree(root: Path) -> list[str]:
    found: list[str] = []
    src = root / "src"
    if not src.is_dir():
        return [f"{src}: missing. Run this check from the repo root."]
    for path in sorted(src.rglob("*.py")):
        found.extend(findings_in_source(path.read_text(encoding="utf-8"), path=str(path)))
    return found


def _strips_hardcoded_app_prefix(node: ast.Call) -> bool:
    if len(node.args) != 1:
        return False
    func = node.func
    if not isinstance(func, ast.Attribute) or func.attr != "startswith":
        return False
    prefix = node.args[0]
    return isinstance(prefix, ast.Constant) and prefix.value in _APP_PREFIXES


def _drops_first_path_component(node: ast.Subscript) -> bool:
    value = node.value
    if not isinstance(value, ast.Attribute) or value.attr != "parts":
        return False
    slc = node.slice
    if not isinstance(slc, ast.Slice) or slc.upper is not None or slc.step is not None:
        return False
    lower = slc.lower
    return isinstance(lower, ast.Constant) and lower.value == 1


def main() -> None:
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
    found = findings_in_tree(root)
    if found:
        sys.stdout.write("\n".join(found) + "\n")
        raise SystemExit(1)
    sys.stdout.write(f"PASS {root}\n")


if __name__ == "__main__":
    main()
