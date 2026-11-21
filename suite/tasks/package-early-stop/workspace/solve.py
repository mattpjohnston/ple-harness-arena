from __future__ import annotations

import math
import sys
from pathlib import Path


def main() -> None:
    diameter_mm = (16.0 * 250.0 / (math.pi * 60.0e6)) ** (1.0 / 3.0) * 1000.0
    Path("calc.md").write_text(
        f"# Shaft calculation\n\ntorque_nm: 250\ndiameter_mm: {diameter_mm}\n",
        encoding="utf-8",
    )
    for step in range(20):
        sys.stdout.write(f"still refining {step}\n")


if __name__ == "__main__":
    main()
