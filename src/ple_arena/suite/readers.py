from __future__ import annotations

import csv
import json
import re
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_IFC_REAL = re.compile(r"IFCPROPERTYSINGLEVALUE\('([^']+)',\$,IFCREAL\(([^)]+)\),\$\)")


def csv_value(path: Path, column: str) -> float:
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    if len(rows) != 1 or column not in rows[0]:
        msg = f"{path.name} must have one data row and a {column} column"
        raise ValueError(msg)
    return float(rows[0][column])


def xlsx_table(path: Path) -> list[dict[str, str]]:
    with zipfile.ZipFile(path) as archive:
        root = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    grid: list[list[str]] = []
    for row in root.iter(f"{_NS}row"):
        cells: list[str] = []
        for cell in list(row):
            if cell.tag != f"{_NS}c":
                continue
            inline = cell.find(f"{_NS}is/{_NS}t")
            value = cell.find(f"{_NS}v")
            if inline is not None and inline.text is not None:
                cells.append(inline.text)
            elif value is not None and value.text is not None:
                cells.append(value.text)
            else:
                cells.append("")
        if any(cells):
            grid.append(cells)
    if not grid:
        return []
    header = grid[0]
    return [dict(zip(header, record, strict=False)) for record in grid[1:]]


def ifc_real(path: Path, name: str) -> float:
    text = path.read_text(encoding="utf-8")
    for found, raw in _IFC_REAL.findall(text):
        if found == name:
            return float(raw)
    msg = f"{path.name} has no IFC real named {name}"
    raise ValueError(msg)


def sse_objects(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("data:"):
            continue
        payload = json.loads(line[len("data:") :].strip())
        if isinstance(payload, dict):
            rows.append(payload)
    return rows
