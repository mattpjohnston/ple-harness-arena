from __future__ import annotations

import json

from ple_arena.interface import ModelReply, TaskMessage

INSTRUCTION = """Design a simply supported steel beam for a synthetic check.

Deliverables:
- report.md
- calc.json

span is 6 m.
load is 10 kN/m.
deflection must be at most 16.7 mm.

Return calc.json with quantities for span, load and deflection, and equilibrium arrays that sum to zero.
Return report.md as a short note.
"""

TASK_ID = "synthetic-beam"
RUN_ID = "2026-11-21T0533Z-tree_search-scripted"


def task_message() -> TaskMessage:
    return TaskMessage(instruction=INSTRUCTION)


def replies() -> tuple[ModelReply, ...]:
    weak = {
        "report.md": "# Beam option A\n\nDeflection 30 mm, over the 16.7 mm limit.\n",
        "calc.json": json.dumps(
            {
                "quantities": [
                    {"name": "span", "value": 6, "unit": "m"},
                    {"name": "load", "value": 10, "unit": "kN/m"},
                    {"name": "deflection", "value": 30, "unit": "mm"},
                ],
                "equilibrium": {"fy": [10, -3]},
            }
        ),
    }
    strong = {
        "report.md": "# Beam option B\n\nDeflection 12 mm, within the 16.7 mm limit.\n",
        "calc.json": json.dumps(
            {
                "quantities": [
                    {"name": "span", "value": 6, "unit": "m"},
                    {"name": "load", "value": 10, "unit": "kN/m"},
                    {"name": "deflection", "value": 12, "unit": "mm"},
                ],
                "equilibrium": {"fy": [30, -15, -15], "mz": [45, -45]},
            }
        ),
    }
    return (
        ModelReply(content=json.dumps({"files": weak}), input_tokens=100, output_tokens=40, model="scripted"),
        ModelReply(content=json.dumps({"files": strong}), input_tokens=80, output_tokens=60, model="scripted"),
    )
