from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> None:
    gap = float(json.loads(Path("gap.json").read_text(encoding="utf-8"))["gap_mm"])
    if gap >= 20:
        sys.stdout.write("clearance ok\n")
        return
    sys.stdout.write("clearance short\n")
    sys.exit(1)


if __name__ == "__main__":
    main()
