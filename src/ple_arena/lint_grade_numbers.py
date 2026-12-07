from __future__ import annotations

import ast
import sys
from pathlib import Path


def findings_in_source(source: str, *, path: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"{path}:{exc.lineno or 1}: {exc.msg}. Fix the syntax, then rerun this check."]
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "number" and _float_can_overflow(node):
            found.append(
                f"{path}:{node.lineno}: float() on a JSON number raises OverflowError for 10**400. "
                "Call ple_arena.grade_numbers.finite_float, or catch OverflowError and reject non-finite values."
            )
    return found


def findings_in_tree(root: Path) -> list[str]:
    src = root / "src"
    if not src.is_dir():
        return [f"{src}: missing. Run this check from the repo root."]
    found: list[str] = []
    for folder in (src, root / "suite"):
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob("*.py")):
            found.extend(findings_in_source(path.read_text(encoding="utf-8"), path=str(path)))
    return found


def _float_can_overflow(fn: ast.FunctionDef) -> bool:
    calls_float = False
    catches_overflow = False
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and _is_builtin_float(node):
            calls_float = True
        elif isinstance(node, ast.ExceptHandler) and _catches_overflow(node):
            catches_overflow = True
    return calls_float and not catches_overflow


def _is_builtin_float(node: ast.Call) -> bool:
    func = node.func
    return isinstance(func, ast.Name) and func.id == "float"


def _catches_overflow(handler: ast.ExceptHandler) -> bool:
    typ = handler.type
    if typ is None:
        return True
    nodes = typ.elts if isinstance(typ, ast.Tuple) else (typ,)
    for node in nodes:
        if isinstance(node, ast.Name) and node.id == "OverflowError":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "OverflowError":
            return True
    return False


def main() -> None:
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
    found = findings_in_tree(root)
    if found:
        sys.stdout.write("\n".join(found) + "\n")
        raise SystemExit(1)
    sys.stdout.write(f"PASS {root}\n")


if __name__ == "__main__":
    main()
