from __future__ import annotations

import pytest

from ple_arena.harnesses.grok_hybrid.plan import parse_plan


@pytest.mark.parametrize("heading", ["Deliverables:", "outputs", "Produce:", "WRITE"])
def test_output_heading_classifies_following_bullets_as_outputs(heading: str) -> None:
    plan = parse_plan(f"{heading}\n- /app/memo.md\n- /app/loads.csv\n")

    assert plan.outputs == ("memo.md", "loads.csv")
    assert plan.inputs == ()
    assert [(spec.kind, spec.path) for spec in plan.checks] == [
        ("deliverable", "memo.md"),
        ("deliverable", "loads.csv"),
    ]


def test_output_list_ends_at_a_blank_line_or_the_next_heading() -> None:
    plan = parse_plan(
        "Deliverables:\n"
        "- /app/memo.md\n"
        "\n"
        "Read /app/loads.csv.\n"
        "\n"
        "Outputs\n"
        "- /app/summary.md\n"
        "Inputs:\n"
        "- /app/geometry.json\n"
    )

    assert plan.outputs == ("memo.md", "summary.md")
    assert plan.inputs == ("loads.csv", "geometry.json")
