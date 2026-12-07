"""Starter dispatch model. pulp is not installed in the task container."""

from __future__ import annotations

import importlib
import sys


def main() -> None:
    pulp = importlib.import_module("pulp")
    demand = 90
    problem = pulp.LpProblem("dispatch", pulp.LpMinimize)
    g1 = pulp.LpVariable("g1", lowBound=0, upBound=50)
    g2 = pulp.LpVariable("g2", lowBound=0, upBound=80)
    problem += 20 * g1 + 35 * g2
    problem += g1 + g2 == demand
    status = problem.solve(pulp.PULP_CBC_CMD(msg=False))
    sys.stdout.write(f"{pulp.LpStatus[status]}\n")


if __name__ == "__main__":
    main()
