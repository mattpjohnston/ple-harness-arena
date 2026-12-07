"""Column lint. ifcopenshell is not installed in the task container."""

from __future__ import annotations

import importlib
import sys


def main() -> None:
    ifcopenshell = importlib.import_module("ifcopenshell")
    sys.stdout.write(ifcopenshell.__name__)


if __name__ == "__main__":
    main()
