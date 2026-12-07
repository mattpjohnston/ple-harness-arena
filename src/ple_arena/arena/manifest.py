from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ple_arena.arena.models import EndpointTarget, ModelSpec
from ple_arena.arena.types import ArenaReport, Cell, JudgeVote, PanelVerdict


@dataclass(frozen=True)
class ResolvedConfig:
    seed: int
    judge_margin: float
    per_turn: float
    per_tool_call: float
    harnesses: tuple[str, ...]
    task_ids: tuple[str, ...]
    model: ModelSpec | None
    judges: tuple[ModelSpec, ...]


def write_run(out: Path, config: ResolvedConfig, report: ArenaReport) -> None:
    resolved = _resolved(config)
    digest = _config_hash(resolved)
    document = _manifest(config, report, resolved, digest)
    out.mkdir(parents=True, exist_ok=True)
    _replace(out / "manifest.json", json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    _replace(out / "report.md", _render(config, report, digest))


def _manifest(
    config: ResolvedConfig,
    report: ArenaReport,
    resolved: dict[str, Any],
    digest: str,
) -> dict[str, Any]:
    panel = report.panel
    return {
        "ballots": [_ballot(vote) for vote in panel.votes],
        "config_hash": digest,
        "harnesses": resolved["harnesses"],
        "judge_margin": config.judge_margin,
        "judges": resolved["judges"],
        "model": resolved["model"],
        "outcome": _outcome(panel),
        "per_tool_call": config.per_tool_call,
        "per_turn": config.per_turn,
        "reason": _reason(panel),
        "results": [_result(cell) for cell in report.cells],
        "seed": config.seed,
        "task_ids": resolved["task_ids"],
        "winner": panel.winner,
        "winning_margin": panel.winning_margin,
    }


def _resolved(config: ResolvedConfig) -> dict[str, Any]:
    return {
        "harnesses": list(config.harnesses),
        "judge_margin": config.judge_margin,
        "judges": [_public_spec(spec) for spec in config.judges],
        "model": None if config.model is None else _public_spec(config.model),
        "per_tool_call": config.per_tool_call,
        "per_turn": config.per_turn,
        "seed": config.seed,
        "task_ids": list(config.task_ids),
    }


def _public_spec(spec: ModelSpec) -> dict[str, Any]:
    target = spec.target
    if isinstance(target, EndpointTarget):
        published: dict[str, Any] = {"kind": "endpoint", "url": target.url}
    else:
        published = {"kind": "command", "argv": list(target.argv)}
    return {
        "api_key_env": spec.api_key_env,
        "family": spec.family,
        "model": spec.model,
        "params": spec.params,
        "target": published,
    }


def _config_hash(resolved: dict[str, Any]) -> str:
    payload = json.dumps(resolved, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(payload).hexdigest()


def _ballot(vote: JudgeVote) -> dict[str, str]:
    return {"harness": vote.harness, "judge": vote.judge, "rationale": vote.rationale}


def _result(cell: Cell) -> dict[str, object]:
    return {
        "cost": cell.cost,
        "error": cell.error,
        "harness": cell.harness,
        "objective": cell.objective,
        "sealed": cell.sealed,
        "task_id": cell.task_id,
        "tool_calls": cell.tool_calls,
        "turns": cell.turns,
    }


def _outcome(panel: PanelVerdict) -> str:
    if panel.ran and panel.winner is not None:
        return "winner"
    if panel.ran:
        return "abstain"
    return "unjudged"


def _reason(panel: PanelVerdict) -> str:
    if not panel.ran:
        return "The panel did not vote."
    if panel.winner is None:
        return "The vote margin is below the judge margin."
    for vote in panel.votes:
        if vote.harness == panel.winner:
            return " ".join(vote.rationale.split())
    return "Ranked by quality, then cost, then name."


def _judge_label(config: ResolvedConfig, panel: PanelVerdict) -> str:
    if config.judges:
        return ", ".join(spec.family for spec in config.judges)
    if panel.votes:
        return ", ".join(vote.judge for vote in panel.votes)
    return "none"


def _render(config: ResolvedConfig, report: ArenaReport, digest: str) -> str:
    panel = report.panel
    vote_margin = "n/a" if panel.winning_margin is None else str(panel.winning_margin)
    if panel.ran and panel.winner is not None:
        shown = f"Winner: {panel.winner}"
    elif panel.ran:
        shown = "No clear winner"
    else:
        shown = "The panel did not vote."
    lines = [
        "# Arena run",
        "",
        f"Config hash: {digest}",
        f"Seed: {config.seed}",
        f"Harnesses: {', '.join(config.harnesses)}",
        "",
        "## Scores",
        "",
    ]
    lines.extend(
        f"- {row.harness}: sealed {row.sealed_count}/{row.task_count}, "
        f"mean objective {row.mean_objective:.4f}, quality {row.quality:.4f}, "
        f"mean cost {row.mean_cost:.4f}"
        for row in report.scores
    )
    lines.extend(
        [
            "",
            "## Panel",
            "",
            f"Judges: {_judge_label(config, panel)}",
            f"Judge margin: {config.judge_margin:.4f}",
            f"Vote margin: {vote_margin}",
            f"Outcome: {shown}",
            f"Reason: {_reason(panel)}",
            "",
        ]
    )
    return "\n".join(lines)


def _replace(path: Path, text: str) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)
