from __future__ import annotations

from collections.abc import Sequence

FORBIDDEN_WORDS = (
    "trap",
    "formula",
    "convert",
    "conversion",
    "hidden",
    "spoiler",
    "hard constraint",
)


def spoiler_hits(instruction: str, disclosures: Sequence[str], answers: Sequence[object]) -> tuple[str, ...]:
    """Words, spec lines, and answer strings an instruction must not contain."""
    hits: list[str] = []
    lowered = instruction.lower()
    hits.extend(word for word in FORBIDDEN_WORDS if word in lowered)
    hits.extend(line for line in disclosures if line in instruction)
    hits.extend(value for value in answers if isinstance(value, str) and value in instruction)
    return tuple(hits)
