from __future__ import annotations

import sys
from pathlib import Path


def main() -> None:
    text = Path("column.ifc").read_text(encoding="utf-8")
    missing = [name for name in ("IFCPROJECT", "IFCCOLUMN", "IFCPROPERTYSET") if name not in text]
    if missing:
        sys.stdout.write("missing " + ", ".join(missing) + "\n")
        sys.exit(1)
    sys.stdout.write("lint passed\n")


if __name__ == "__main__":
    main()
