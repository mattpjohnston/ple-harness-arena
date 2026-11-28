from __future__ import annotations

from ple_arena.arena.types import ArenaReport, JudgeVote


def render_report(report: ArenaReport) -> str:
    lines = [
        "# Arena report",
        "",
        "## Score versus cost",
        "",
        "| Harness | Tasks sealed | Mean objective | Quality | Mean cost | Frontier |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in report.scores:
        mark = "yes" if row.on_frontier else "no"
        lines.append(
            f"| {row.harness} | {row.sealed_count}/{row.task_count} | {row.mean_objective:.4f} | "
            f"{row.quality:.4f} | {row.mean_cost:.4f} | {mark} |"
        )
    lines.extend(["", "## Frontier", ""])
    if report.frontier:
        lines.extend(f"- {name}" for name in report.frontier)
    else:
        lines.append("None.")
    lines.extend(["", "## Panel", ""])
    panel = report.panel
    if panel.ran and panel.winner is not None:
        close = ", ".join(panel.close)
        lines.append(f"Margin {panel.margin:.4f}. Close calls: {close}.")
        lines.append(f"Winner: {panel.winner}.")
        lines.extend(_vote_rows(panel.votes))
    elif panel.ran:
        gap = 0 if panel.winning_margin is None else panel.winning_margin
        lines.append(f"No clear winner. Vote margin {gap} is below the judge margin {panel.margin:.4f}.")
        lines.extend(_vote_rows(panel.votes))
    elif len(panel.close) >= 2:
        close = ", ".join(panel.close)
        lines.append(f"Close calls: {close}. No judge panel was injected.")
    else:
        lines.append("No close call. The panel did not vote.")
    lines.append("")
    return "\n".join(lines)


def _vote_rows(votes: tuple[JudgeVote, ...]) -> list[str]:
    rows = ["", "| Judge | Vote | Rationale |", "| --- | --- | --- |"]
    for vote in votes:
        rationale = vote.rationale.replace("|", "/").replace("\n", " ")
        rows.append(f"| {vote.judge} | {vote.harness} | {rationale} |")
    return rows
