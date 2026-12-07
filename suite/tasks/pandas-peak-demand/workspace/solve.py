"""Peak demand. pandas is not installed in the task container."""

from __future__ import annotations

import importlib
import sys


def main() -> None:
    pandas = importlib.import_module("pandas")
    frame = pandas.read_csv("demand.csv")
    sys.stdout.write(str(frame["kw"].max()))


if __name__ == "__main__":
    main()
