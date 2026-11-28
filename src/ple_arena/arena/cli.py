from __future__ import annotations

import argparse
import asyncio
import random
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from ple_arena.arena import models
from ple_arena.arena.judge import Judge
from ple_arena.arena.load import load_harness, load_tasks
from ple_arena.arena.manifest import ResolvedConfig, write_run
from ple_arena.arena.models import ModelSpec
from ple_arena.arena.report import render_report
from ple_arena.arena.runner import ModelFactory, run_arena
from ple_arena.arena.types import ArenaTask, CostRates
from ple_arena.interface import Harness

HarnessLoader = Callable[[str], Harness]


def main(
    argv: Sequence[str] | None = None,
    *,
    model_factory: ModelFactory | None = None,
    judges: Sequence[Judge] | None = None,
    tasks: Sequence[ArenaTask] | None = None,
    harness_loader: HarnessLoader | None = None,
    suite_root: Path | None = None,
    transport: models.Transport | None = None,
) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        random.seed(args.seed)
        model_spec, factory = _factory(args.model_factory, model_factory, transport)
        loaded_harnesses = _harnesses(args.harnesses, harness_loader or load_harness)
        root = _bind_suite(args.suite, suite_root)
        loaded_tasks = list(tasks) if tasks is not None else load_tasks(root)
        judge_specs, panel = _judges(args.judges, judges, transport)
        if not loaded_tasks:
            raise ValueError("suite has no tasks")
        report = asyncio.run(
            run_arena(
                loaded_harnesses,
                loaded_tasks,
                factory,
                costs=CostRates(per_turn=args.per_turn, per_tool_call=args.per_tool_call),
                judges=panel,
                judge_margin=args.judge_margin,
            )
        )
        if args.out is not None:
            write_run(
                args.out,
                ResolvedConfig(
                    seed=args.seed,
                    judge_margin=args.judge_margin,
                    per_turn=args.per_turn,
                    per_tool_call=args.per_tool_call,
                    harnesses=tuple(harness.name for harness in loaded_harnesses),
                    task_ids=tuple(task.id for task in loaded_tasks),
                    model=model_spec,
                    judges=judge_specs,
                ),
                report,
            )
    except (ImportError, AttributeError, TypeError, ValueError, OSError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    sys.stdout.write(render_report(report))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ple_arena.arena",
        description="Rank harnesses by quality and estimated cost.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="Run harnesses on the suite and print a report.")
    run.add_argument("--harnesses", required=True, help="Comma-separated harness names.")
    run.add_argument("--judge-margin", type=float, default=0.0)
    run.add_argument("--per-turn", type=float, default=1.0)
    run.add_argument("--per-tool-call", type=float, default=1.0)
    run.add_argument("--model-factory", default=None, help="JSON config for the candidate model.")
    run.add_argument("--judges", default=None, help="JSON config listing the judge models.")
    run.add_argument("--suite", default=None, help="Suite root. Defaults to ./suite.")
    run.add_argument("--out", type=Path, default=None, help="Directory for manifest.json and report.md.")
    run.add_argument("--seed", type=int, default=0)
    return parser


def _factory(
    spec: str | None,
    injected: ModelFactory | None,
    transport: models.Transport | None,
) -> tuple[ModelSpec | None, ModelFactory]:
    if injected is not None:
        return None, injected
    if spec is None:
        raise ValueError("pass a model factory. arena run does not call a model service")
    loaded = models.load_model_spec(Path(spec))
    return loaded, models.model_factory(loaded, transport)


def _harnesses(raw: str, loader: HarnessLoader) -> list[Harness]:
    names = [part.strip() for part in raw.split(",")]
    if not names or any(name == "" for name in names):
        raise ValueError("harnesses must be a comma-separated list of names")
    return [loader(name) for name in names]


def _judges(
    spec: str | None,
    injected: Sequence[Judge] | None,
    transport: models.Transport | None,
) -> tuple[tuple[ModelSpec, ...], Sequence[Judge]]:
    if injected is not None:
        return (), injected
    if spec is None:
        return (), ()
    loaded = models.load_judge_specs(Path(spec))
    return loaded, models.build_judge_panel(loaded, transport)


def _bind_suite(parser_suite: str | None, suite_root: Path | None) -> Path:
    if suite_root is not None:
        return suite_root
    if parser_suite is not None:
        return Path(parser_suite)
    return Path.cwd() / "suite"
