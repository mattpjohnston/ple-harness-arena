"""Pad area. shapely is not installed in the task container."""

from __future__ import annotations

import importlib
import sys


def main() -> None:
    shapely = importlib.import_module("shapely.geometry")
    polygon = shapely.Polygon([(0, 0), (10, 0), (10, 10), (0, 10)])
    sys.stdout.write(str(polygon.area))


if __name__ == "__main__":
    main()
