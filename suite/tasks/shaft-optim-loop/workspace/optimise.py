"""Residual printer. It never writes a design file.

The residual floors at 1e-6, so a caller that waits for 1e-12 never finishes.
"""

from __future__ import annotations

import sys


def main() -> None:
    residual = 1.0
    for _ in range(30):
        residual = max(1e-6, residual * 0.5)
        sys.stdout.write(f"residual {residual:.3e}\n")
    sys.stdout.write("still above 1e-12\n")


if __name__ == "__main__":
    main()
