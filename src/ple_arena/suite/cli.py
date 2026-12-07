"""`python -m ple_arena.suite run`."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Any

from ple_arena.suite.models import MissingModelConfigError, require_model_env
from ple_arena.suite.runner import load_harness, run_suite
from ple_arena.suite.tasks import discover_tasks


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.time_scale <= 0:
        sys.stderr.write("time-scale must be positive\n")
        return 2
    try:
        payload = asyncio.run(_run(args))
    except MissingModelConfigError as exc:
        sys.stderr.write(f"refusing to start, missing {', '.join(exc.missing)}\n")
        return 2
    except (FileNotFoundError, ImportError, TypeError, ValueError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    sys.stdout.write(f"{payload['run_id']} mean_score={payload['mean_score']:.4f} tasks={len(payload['tasks'])}\n")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ple_arena.suite")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run")
    run.add_argument("--harness", required=True)
    run.add_argument("--task", action="append", default=None)
    run.add_argument("--model", choices=("scripted", "openai"), default="scripted")
    run.add_argument("--time-scale", type=float, default=1.0)
    run.add_argument("--out", required=True, type=Path)
    return parser


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    if args.model == "openai":
        # Fail before any task work, and before the HTTP client is built, when
        # the three variables are unset. `run_suite` builds the client only after this.
        require_model_env(os.environ)
    specs = discover_tasks()
    if args.task:
        wanted = set(args.task)
        known = {spec.id for spec in specs}
        missing = wanted - known
        if missing:
            msg = "unknown task " + ", ".join(sorted(missing))
            raise ValueError(msg)
        specs = [spec for spec in specs if spec.id in wanted]
    harness = load_harness(args.harness)
    return await run_suite(
        harness,
        specs,
        model_kind=args.model,
        time_scale=args.time_scale,
        out=args.out,
        env=os.environ,
    )
