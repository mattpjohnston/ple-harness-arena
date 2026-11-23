"""One result shape for every diagnostic."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Finding:
    name: str
    ok: bool
    detail: str

    def to_json(self) -> dict[str, object]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


@dataclass(frozen=True)
class Report:
    ok: bool
    findings: tuple[Finding, ...]

    @staticmethod
    def from_findings(findings: tuple[Finding, ...] | list[Finding]) -> Report:
        items = tuple(findings)
        return Report(bool(items) and all(item.ok for item in items), items)

    def to_json(self) -> dict[str, object]:
        return {"ok": self.ok, "findings": [item.to_json() for item in self.findings]}
