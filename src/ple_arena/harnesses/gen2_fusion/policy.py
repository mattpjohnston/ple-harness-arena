from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

ENV_OFF = "PLE_ARENA_GEN2_OFF"


class Branch(Enum):
    PARENT = "parent"
    MODEL = "model"
    CRITIC = "critic"


@dataclass(frozen=True)
class FusionPolicy:
    enabled: frozenset[Branch]

    def allows(self, branch: Branch) -> bool:
        return branch in self.enabled


def policy_from_env(env: Mapping[str, str]) -> FusionPolicy:
    return parse_off(env.get(ENV_OFF, ""))


def parse_off(raw: str) -> FusionPolicy:
    off: set[Branch] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        match = next((branch for branch in Branch if branch.value == token), None)
        if match is None or match is Branch.PARENT:
            msg = f"{ENV_OFF} cannot turn off {token}"
            raise ValueError(msg)
        off.add(match)
    return FusionPolicy(frozenset(Branch) - off)
