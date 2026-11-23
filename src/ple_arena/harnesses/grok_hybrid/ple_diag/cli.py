"""Command line for the copied toolkit. Prints one JSON report and exits 0 or 1."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .deliverable import check_deliverable_path
from .mesh import check_mesh_data
from .report import Finding, Report
from .stability import check_stability_data
from .units import check_units_data

_KINDS = frozenset({"units", "mesh", "stability", "deliverable"})


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        report = _dispatch(args.command, args)
    except ValueError as exc:
        report = Report.from_findings((Finding("spec", False, str(exc)),))
    sys.stdout.write(json.dumps(report.to_json()))
    sys.stdout.write("\n")
    return 0 if report.ok else 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ple_diag")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("units", "mesh", "stability", "deliverable"):
        command = sub.add_parser(name)
        command.add_argument("--path", required=True)
    gate = sub.add_parser("gate")
    gate.add_argument("--plan", required=True)
    return parser


def _dispatch(command: str, args: argparse.Namespace) -> Report:
    if command == "gate":
        return _gate(_resolve(args.plan))
    path = _resolve(args.path)
    if command == "deliverable":
        report = check_deliverable_path(path)
    else:
        payload = _load_json(path)
        if command == "units":
            report = check_units_data(payload)
        elif command == "mesh":
            report = check_mesh_data(payload)
        elif command == "stability":
            report = check_stability_data(payload)
        else:
            msg = f"unknown command {command}"
            raise ValueError(msg)
    return _prefix(command, str(args.path), report)


def _gate(plan_path: Path) -> Report:
    data = _load_json(plan_path)
    if not isinstance(data, dict) or not isinstance(data.get("checks"), list) or not data["checks"]:
        msg = "plan needs a non-empty checks list"
        raise ValueError(msg)
    findings: list[Finding] = []
    has_deliverable = False
    for raw in data["checks"]:
        if isinstance(raw, dict) and raw.get("kind") == "deliverable":
            has_deliverable = True
        findings.extend(_one_check(raw).findings)
    if not has_deliverable:
        findings.append(Finding("deliverable", False, "at least one completed deliverable is required"))
    return Report.from_findings(findings)


def _one_check(raw: object) -> Report:
    if not isinstance(raw, dict):
        msg = "check must be an object"
        raise ValueError(msg)
    kind = raw.get("kind")
    path = raw.get("path")
    if not isinstance(kind, str) or kind not in _KINDS or not isinstance(path, str) or not path:
        msg = "check needs kind and path"
        raise ValueError(msg)
    target = _resolve(path)
    if kind == "deliverable":
        report = check_deliverable_path(target)
    elif not target.is_file():
        report = Report.from_findings((Finding("open", False, "file is missing"),))
    else:
        payload = _load_json(target)
        if kind == "units":
            report = check_units_data(payload)
        elif kind == "mesh":
            report = check_mesh_data(payload)
        else:
            report = check_stability_data(payload)
    return _prefix(kind, path, report)


def _prefix(kind: str, path: str, report: Report) -> Report:
    return Report.from_findings(
        tuple(Finding(f"{kind}:{path}:{item.name}", item.ok, item.detail) for item in report.findings)
    )


def _load_json(path: Path) -> object:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        msg = f"cannot read {path.name}: {exc}"
        raise ValueError(msg) from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        msg = f"invalid JSON in {path.name}: {exc.msg}"
        raise ValueError(msg) from exc


def _resolve(path: str) -> Path:
    root = Path.cwd().resolve()
    candidate = Path(path)
    target = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
    if not target.is_relative_to(root):
        msg = f"path escapes the workdir: {path}"
        raise ValueError(msg)
    return target
