from __future__ import annotations

import ast
import csv
import io
import json
import math
import re
import threading
import zipfile
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal
from xml.etree import ElementTree

from sympy import N, SympifyError, sympify

CheckName = Literal["units", "residual", "code_column", "file_type", "objective"]

_TOL = 1e-6
_MAX_EQUATION = 200
_PDF_MIN = 64
_IFC_MIN = 64
_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_BOUND = r"[+-]?(?:nan|inf|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"
_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_UNIT_TOKEN = r"[A-Za-z][A-Za-z0-9]*"
_EXPR_CHARS = re.compile(r"^[0-9A-Za-z_+\-*/().,\s^]+$")
_DELIVERABLE = re.compile(r"(?m)^deliverable:\s*(\S+)\s*$")
_TICK_PATH = re.compile(r"`(/[^`\s]+)`")
_INPUT_DIR = re.compile(r"/(?:in|input|inputs|data|brief)(?:/|$)")
_OUTPUT_DIR = re.compile(r"/(?:out|output|deliverables)(?:/|$)")
_INPUT_CUE = re.compile(
    r"(?i)\b(?:based\s+on|is\s+the\s+input|reading|read|input|source|given|attached|provided|"
    r"consult|inspect|using|use|see|review|open|load|check|from|contains|has|holds|lists|defines|"
    r"provides|specifies|describes|gives|stores)\b"
)
_OUTPUT_CUE = re.compile(
    r"(?i)\b(?:is\s+the\s+(?:deliverable|output)|deliverable|write|deliver|save|produce|output|create|put)\b"
)
_ROW_TAGS = frozenset({"row", "tr"})
_CELL_TAGS = frozenset({"c", "td", "th", "tc"})
_BREAK_TAGS = frozenset({"p", "br", "div", "li"})
_MARKUP = frozenset({".html", ".htm", ".xml", ".xhtml", ".svg"})
_SCORED_SUFFIX = frozenset(
    {
        ".md",
        ".txt",
        ".csv",
        ".tsv",
        ".py",
        ".yaml",
        ".yml",
        ".toml",
        ".rst",
        ".tex",
        ".sql",
        ".ini",
        ".cfg",
        ".conf",
        ".log",
        ".sh",
        ".js",
        ".ts",
        ".rs",
        ".pdf",
        ".xlsx",
        ".docx",
        ".pptx",
        ".ifc",
        ".json",
        ".html",
        ".htm",
        ".xml",
        ".xhtml",
        ".svg",
    }
)
_PROSE_PATH = re.compile(
    r"(/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+\.(?:"
    + "|".join(sorted((item[1:] for item in _SCORED_SUFFIX), key=len, reverse=True))
    + r"))\b",
    re.IGNORECASE,
)
_ABBREV = ("e.g.", "i.e.", "etc.")
_PREFIX = re.compile(r"</?([A-Za-z_][\w.-]*):")
_PUNCT_TAIL = re.compile(r"[\s`'\".,;:()\[\]{}]*$")
_MAX_POW = 12
_EVAL_SEC = 1.0
_UNIT = re.compile(rf"(?m)^unit:\s*({_NAME})\s+({_UNIT_TOKEN})\s*$")
_RESIDUAL = re.compile(r"(?m)^residual:\s*required\s*$")
_CODE = re.compile(rf"(?m)^code:\s*({_NAME})\s+({_BOUND})\s+({_BOUND})\s*$", re.IGNORECASE)
_QUANTITY = re.compile(rf"(?<![A-Za-z0-9_])({_NAME})\s*[:=]\s*{_NUMBER}\s+({_UNIT_TOKEN})(?![A-Za-z0-9_])")
_EQUATION = re.compile(r"(?m)^equation:\s*(.+?)\s*$")
_OBJECTIVE = re.compile(rf"(?m)^objective:\s*({_BOUND})\s*$", re.IGNORECASE)
_STAMPS = frozenset(
    {
        b"# draft\n",
        b"%PDF-1.4\n",
        b"{}\n",
        b"column\n",
        b"ISO-10303-21;\n",
        b"",
    }
)
_OOXML = {
    ".xlsx": ("xl/workbook.xml", b"spreadsheetml.sheet"),
    ".docx": ("word/document.xml", b"wordprocessingml.document"),
    ".pptx": ("ppt/presentation.xml", b"presentationml.presentation"),
}


@dataclass(frozen=True)
class _Dimension:
    mass: int
    length: int
    time: int


_DIMENSIONS: dict[str, _Dimension] = {
    "g": _Dimension(1, 0, 0),
    "kg": _Dimension(1, 0, 0),
    "m": _Dimension(0, 1, 0),
    "cm": _Dimension(0, 1, 0),
    "mm": _Dimension(0, 1, 0),
    "km": _Dimension(0, 1, 0),
    "s": _Dimension(0, 0, 1),
    "min": _Dimension(0, 0, 1),
    "h": _Dimension(0, 0, 1),
    "N": _Dimension(1, 1, -2),
    "kN": _Dimension(1, 1, -2),
    "MN": _Dimension(1, 1, -2),
    "Pa": _Dimension(1, -1, -2),
    "kPa": _Dimension(1, -1, -2),
    "MPa": _Dimension(1, -1, -2),
    "GPa": _Dimension(1, -1, -2),
}


@dataclass(frozen=True)
class UnitNeed:
    symbol: str
    unit: str


@dataclass(frozen=True)
class CodeNeed:
    column: str
    lo: float
    hi: float


@dataclass(frozen=True)
class Obligations:
    files: tuple[str, ...]
    units: tuple[UnitNeed, ...]
    residual: bool
    codes: tuple[CodeNeed, ...]


@dataclass(frozen=True)
class Failure:
    check: CheckName
    path: str
    detail: str


@dataclass(frozen=True)
class Report:
    failures: tuple[Failure, ...]
    passes: int
    objective: float | None


@dataclass(frozen=True)
class Sealed:
    objective: float | None
    files: tuple[tuple[str, bytes], ...]


def parse_obligations(instruction: str, workdir: str) -> Obligations:
    paths: list[str] = []
    for raw in _DELIVERABLE.findall(instruction):
        _add_path(paths, raw, workdir)
    if not paths:
        doc = _index(instruction)
        for raw in _TICK_PATH.findall(instruction):
            _add_loose_path(paths, doc, raw, workdir)
        for raw in _PROSE_PATH.findall(instruction):
            _add_loose_path(paths, doc, raw, workdir)
    if not paths:
        fallback = _resolve("out/draft.md", workdir)
        paths.append(fallback or f"{workdir.rstrip('/')}/out/draft.md")
    units = tuple(UnitNeed(symbol, unit) for symbol, unit in _UNIT.findall(instruction))
    codes = tuple(CodeNeed(column, float(lo), float(hi)) for column, lo, hi in _CODE.findall(instruction))
    return Obligations(files=tuple(paths), units=units, residual=_RESIDUAL.search(instruction) is not None, codes=codes)


def verify_draft(files: Mapping[str, bytes | None], obligations: Obligations) -> Report:
    failures: list[Failure] = []
    passes = 0
    texts = _texts(files)
    for path, _text in texts:
        passes += 1
        failure = _file_type(path, files.get(path))
        if failure is not None:
            failures.append(failure)
    fallback = texts[0][0] if texts else "-"
    for need in obligations.units:
        passes += 1
        failures.extend(_unit_failures(texts, need, fallback))
    if obligations.residual or any(_EQUATION.search(text) for _path, text in texts):
        passes += 1
        failures.extend(_residual_failures(texts, obligations.residual, fallback))
    for need in obligations.codes:
        passes += 1
        failures.extend(_code_failures(texts, need, fallback))
    objective_failures, objective = _objective(texts)
    failures.extend(objective_failures)
    return Report(tuple(failures), passes, objective)


def advance(
    sealed: Sealed | None, *, objective: float | None, files: tuple[tuple[str, bytes], ...]
) -> tuple[Sealed, str]:
    fresh = Sealed(objective, files)
    if sealed is None:
        return fresh, "seal"
    if _higher(objective, sealed.objective):
        return fresh, "keep"
    return sealed, "reject"


def _higher(new: float | None, old: float | None) -> bool:
    if new is None:
        return False
    if old is None:
        return True
    return new > old


def _add_path(paths: list[str], raw: str, workdir: str) -> None:
    resolved = _resolve(raw, workdir)
    if resolved and resolved not in paths:
        paths.append(resolved)


def _resolve(path: str, workdir: str) -> str | None:
    raw = path.replace("\\", "/")
    root = workdir.rstrip("/") or "/"
    if "\x00" in raw:
        return None
    if not raw.startswith("/"):
        raw = f"{root}/{raw}"
    parts: list[str] = []
    for piece in raw.split("/"):
        if piece in ("", "."):
            continue
        if piece == "..":
            if not parts:
                return None
            parts.pop()
            continue
        parts.append(piece)
    full = "/" + "/".join(parts)
    if full.startswith(f"{root}/"):
        return full
    return None


def _texts(files: Mapping[str, bytes | None]) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for path, data in files.items():
        rows.append((path, "" if data is None else deliverable_text(path, data)))
    return rows


def deliverable_text(path: str, data: bytes) -> str:
    suffix = Path(path).suffix.lower()
    if suffix in _OOXML:
        members = _zip_members(data)
        if members is None:
            return ""
        indexed = _indexed_members(members)
        strings = _shared_strings(indexed) if suffix == ".xlsx" else ()
        parts = [
            _markup_text(item.decode("utf-8", errors="replace"), xml=True, strings=strings)
            for name, item in indexed.items()
            if _visible_part(suffix, name) and _xml_member(name, item)
        ]
        printed = _printed_text(suffix, indexed, strings)
        if printed:
            parts.append(printed)
        return "\n".join(part for part in parts if part)
    if suffix == ".pdf":
        return _pdf_visible(_pdf_text(data))
    try:
        raw = data.decode("utf-8")
    except UnicodeDecodeError:
        raw = data.decode("latin-1", errors="replace")
    if suffix in _MARKUP:
        return _markup_text(raw, xml=suffix not in {".html", ".htm"})
    return raw


class _HtmlCells(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self.loose: list[str] = []
        self.row: list[str] | None = None
        self.row_text: list[str] = []
        self.cell: list[str] | None = None
        self.buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        self._open(_local(tag), empty=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        self._open(_local(tag), empty=True)

    def handle_endtag(self, tag: str) -> None:
        name = _local(tag)
        if name in _CELL_TAGS:
            self._close_cell()
        elif name in _ROW_TAGS:
            self._close_row()
        elif name in _BREAK_TAGS and self.cell is None and self.row is None:
            self._flush_buf()

    def handle_data(self, data: str) -> None:
        if self.cell is not None:
            self.cell.append(data)
        elif self.row is not None:
            self.row_text.append(data)
        else:
            self.buf.append(data)

    def close(self) -> None:
        super().close()
        self._close_row()
        self._flush_buf()

    def _open(self, name: str, *, empty: bool) -> None:
        if name in _BREAK_TAGS:
            if self.cell is not None:
                self.cell.append("\n")
            elif self.row is None:
                self._flush_buf()
            return
        if name in _ROW_TAGS:
            if self.cell is None:
                self._flush_buf()
            self._close_row()
            if not empty:
                self.row = []
                self.row_text = []
            return
        if name not in _CELL_TAGS:
            return
        if self.row is None:
            self.row = []
        self._close_cell()
        if empty:
            self.row.append("")
        else:
            self.cell = []

    def _flush_buf(self) -> None:
        text = "".join(self.buf).strip()
        self.buf = []
        if text:
            self.loose.append(text)

    def _close_cell(self) -> None:
        if self.cell is None or self.row is None:
            return
        self.row.append("".join(self.cell))
        self.cell = None

    def _close_row(self) -> None:
        self._close_cell()
        if self.row is not None:
            if self.row:
                self.rows.append(self.row)
            text = "".join(self.row_text).strip()
            if text:
                self.loose.append(text)
        self.row = None
        self.row_text = []


_XML_DECL = re.compile(r"<\?xml[^?]*\?>", re.IGNORECASE)
_BLOCK_TAGS = frozenset({"p", "li"})
_CSV_LIMIT = 131072


def _markup_text(text: str, *, xml: bool, strings: tuple[str, ...] = ()) -> str:
    if xml:
        try:
            root = _parse_xml(text)
        except ElementTree.ParseError:
            rows, loose = _html_rows(text)
        else:
            rows, loose = _xml_rows(root, strings)
    else:
        rows, loose = _html_rows(text)
    return _join_cells(rows, loose)


def _html_rows(text: str) -> tuple[list[list[str]], str]:
    parser = _HtmlCells()
    parser.feed(text)
    parser.close()
    return parser.rows, "\n".join(parser.loose)


def _parse_xml(text: str) -> ElementTree.Element:
    stripped = _XML_DECL.sub("", text.lstrip("\ufeff"), count=1).lstrip()
    try:
        return ElementTree.fromstring(stripped)
    except ElementTree.ParseError:
        return ElementTree.fromstring(_xml_fragment(stripped))


def _xml_fragment(text: str) -> str:
    prefixes = sorted(set(_PREFIX.findall(text)))
    decls = " ".join(f'xmlns:{name}="urn:{name}"' for name in prefixes)
    return f"<root {decls}>{text}</root>"


_SHEET_PART = re.compile(r"xl/worksheets/sheet\d+\.xml\Z")
_SLIDE_PART = re.compile(r"ppt/slides/slide\d+\.xml\Z")
_HEADER_PART = re.compile(r"word/header\d+\.xml\Z")
_FOOTER_PART = re.compile(r"word/footer\d+\.xml\Z")
_CHART_PART = re.compile(r"(?:word|xl|ppt)/charts/chart\d+\.xml\Z")
_CHARTSHEET_PART = re.compile(r"xl/chartsheets/(?:chart)?sheet\d+\.xml\Z")
_NOTE_FILES = (("word/footnotes.xml", "footnote"), ("word/endnotes.xml", "endnote"))
_SHAPE_TAGS = frozenset({"sp", "graphicframe"})
_TITLE_TYPES = frozenset({"title", "ctrtitle"})
_CONTENT_TYPES = frozenset({"obj", "body"})
_HF_KINDS = frozenset({"dt", "ftr", "hdr", "sldnum"})
_HF_OFF = frozenset({"0", "false", "off"})


def _visible_part(suffix: str, name: str) -> bool:
    lowered = name.replace("\\", "/").lstrip("/").lower()
    if suffix == ".docx":
        return (
            lowered == "word/document.xml"
            or _HEADER_PART.fullmatch(lowered) is not None
            or _FOOTER_PART.fullmatch(lowered) is not None
        )
    if suffix == ".xlsx":
        return _SHEET_PART.fullmatch(lowered) is not None
    if suffix == ".pptx":
        return _SLIDE_PART.fullmatch(lowered) is not None
    return False


def _indexed_members(members: dict[str, bytes]) -> dict[str, bytes]:
    return {name.replace("\\", "/").lstrip("/").lower(): item for name, item in members.items()}


def _try_xml(data: bytes) -> ElementTree.Element | None:
    try:
        return _parse_xml(data.decode("utf-8", errors="replace"))
    except ElementTree.ParseError:
        return None


def _printed_text(suffix: str, indexed: dict[str, bytes], strings: tuple[str, ...]) -> str:
    chunks = [_chart_text(indexed, suffix)]
    if suffix == ".docx":
        chunks.append(_note_text(indexed))
    elif suffix == ".pptx":
        chunks.append(_notes_text(indexed, strings))
        chunks.append(_deck_static(indexed))
    return "\n".join(chunk for chunk in chunks if chunk)


def _note_text(indexed: dict[str, bytes]) -> str:
    chunks: list[str] = []
    for part, tag in _NOTE_FILES:
        data = indexed.get(part)
        if data is None or not _xml_member(part, data):
            continue
        ids = _note_ids(indexed, f"{tag}reference")
        root = _try_xml(data)
        if root is None or not ids:
            continue
        for node in root.iter():
            if _local(node.tag) == tag and (_attr(node, "id") or "") in ids:
                text = _element_text(node).strip()
                if text:
                    chunks.append(text)
    return "\n".join(chunks)


def _note_ids(indexed: dict[str, bytes], ref: str) -> set[str]:
    ids: set[str] = set()
    for name, data in indexed.items():
        if (
            name != "word/document.xml"
            and _HEADER_PART.fullmatch(name) is None
            and _FOOTER_PART.fullmatch(name) is None
        ):
            continue
        if not _xml_member(name, data):
            continue
        root = _try_xml(data)
        if root is None:
            continue
        for node in root.iter():
            if _local(node.tag) == ref:
                wid = _attr(node, "id")
                if wid:
                    ids.add(wid)
    return ids


def _chart_roots(indexed: dict[str, bytes], suffix: str) -> list[str]:
    roots = [name for name in indexed if _visible_part(suffix, name)]
    if suffix == ".xlsx":
        roots.extend(name for name in indexed if _CHARTSHEET_PART.fullmatch(name))
    return roots


def _chart_text(indexed: dict[str, bytes], suffix: str) -> str:
    stack = _chart_roots(indexed, suffix)
    seen: set[str] = set()
    lines: list[str] = []
    while stack:
        part = stack.pop()
        if part in seen:
            continue
        seen.add(part)
        for kind, target in _links(indexed, part):
            if kind == "chart" and _CHART_PART.fullmatch(target):
                if target in seen:
                    continue
                seen.add(target)
                lines.extend(_chart_titles(indexed.get(target)))
            elif kind == "drawing":
                stack.append(target)
    return "\n".join(line for line in lines if line)


def _chart_titles(data: bytes | None) -> list[str]:
    if data is None or not _xml_member("chart.xml", data):
        return []
    root = _try_xml(data)
    if root is None:
        return []
    lines: list[str] = []
    for node in root.iter():
        if _local(node.tag) != "title":
            continue
        text = _rendered_title(node).strip()
        if text:
            lines.append(text)
    return lines


def _rendered_title(node: ElementTree.Element) -> str:
    parts: list[str] = []

    def walk(element: ElementTree.Element) -> None:
        local = _local(element.tag)
        if local == "f":
            return
        if local == "p" and parts and not parts[-1].endswith("\n"):
            parts.append("\n")
        if local in {"t", "v"} and element.text:
            parts.append(element.text)
        for child in list(element):
            walk(child)

    for child in list(node):
        walk(child)
    return "".join(parts)


def _notes_text(indexed: dict[str, bytes], strings: tuple[str, ...]) -> str:
    chunks: list[str] = []
    for name in indexed:
        if _SLIDE_PART.fullmatch(name) is None:
            continue
        for kind, target in _links(indexed, name):
            if kind != "notesslide":
                continue
            data = indexed.get(target)
            if data is None or not _xml_member(target, data):
                continue
            chunks.append(_markup_text(data.decode("utf-8", errors="replace"), xml=True, strings=strings))
    return "\n".join(chunk for chunk in chunks if chunk)


def _deck_static(indexed: dict[str, bytes]) -> str:
    chunks: list[str] = []
    for name, data in indexed.items():
        if _SLIDE_PART.fullmatch(name) is None:
            continue
        layout = _one_link(indexed, name, "slidelayout")
        layout_data = indexed.get(layout) if layout else None
        layout_ok = bool(layout and layout_data is not None and _xml_member(layout, layout_data))
        master = _one_link(indexed, layout, "slidemaster") if layout_ok and layout else None
        master_data = indexed.get(master) if master else None
        master_ok = bool(master and master_data is not None and _xml_member(master, master_data))
        visible = _hf_visible(
            master_data if master_ok else None,
            layout_data if layout_ok else None,
            data,
        )
        if layout_ok and layout_data is not None:
            chunks.append(_static_shapes(layout_data, _ph_keys(data), visible, placeholders=True))
        if master_ok and master_data is not None:
            chunks.append(_static_shapes(master_data, set(), visible, placeholders=False))
    return "\n".join(chunk for chunk in chunks if chunk)


def _static_shapes(
    data: bytes,
    hidden: set[tuple[str, str]],
    visible_hf: dict[str, bool],
    *,
    placeholders: bool,
) -> str:
    root = _try_xml(data)
    if root is None:
        return ""
    lines: list[str] = []
    for node in root.iter():
        if _local(node.tag) not in _SHAPE_TAGS:
            continue
        key = _shape_ph(node)
        if key is not None and (not placeholders or key in hidden or not visible_hf.get(key[0], True)):
            continue
        text = _element_text(node).strip()
        if text:
            lines.append(text)
    return "\n".join(lines)


def _hf_level(data: bytes | None) -> dict[str, bool] | None:
    if data is None:
        return None
    root = _try_xml(data)
    if root is None:
        return None
    found: dict[str, bool] | None = None
    for node in root.iter():
        if _local(node.tag) != "hf":
            continue
        flags = dict.fromkeys(_HF_KINDS, True)
        for kind in _HF_KINDS:
            raw = _attr(node, kind)
            if raw is None:
                continue
            flags[kind] = raw.strip().lower() not in _HF_OFF
        found = flags
    return found


def _hf_visible(master: bytes | None, layout: bytes | None, slide: bytes) -> dict[str, bool]:
    visible = dict.fromkeys(_HF_KINDS, False)
    for data in (master, layout, slide):
        flags = _hf_level(data)
        if flags is not None:
            visible = flags
    return visible


def _ph_keys(data: bytes) -> set[tuple[str, str]]:
    root = _try_xml(data)
    if root is None:
        return set()
    return {_ph_identity(node) for node in root.iter() if _local(node.tag) == "ph"}


def _shape_ph(shape: ElementTree.Element) -> tuple[str, str] | None:
    for node in shape.iter():
        if _local(node.tag) == "ph":
            return _ph_identity(node)
    return None


def _ph_identity(node: ElementTree.Element) -> tuple[str, str]:
    raw = (_attr(node, "type") or "").lower()
    if raw in _TITLE_TYPES:
        kind = "title"
    elif not raw or raw in _CONTENT_TYPES:
        kind = "obj"
    else:
        kind = raw
    return (kind, _canonical_idx(_attr(node, "idx")))


def _canonical_idx(idx: str | None) -> str:
    if not idx:
        return "0"
    if idx.isdigit():
        return str(int(idx))
    return idx


def _one_link(indexed: dict[str, bytes], part: str, kind: str) -> str | None:
    for link, target in _links(indexed, part):
        if link == kind:
            return target
    return None


def _rels_name(part: str) -> str:
    if "/" in part:
        parent, leaf = part.rsplit("/", 1)
        return f"{parent}/_rels/{leaf}.rels"
    return f"_rels/{part}.rels"


def _links(indexed: dict[str, bytes], part: str) -> list[tuple[str, str]]:
    rels = _rels_name(part)
    data = indexed.get(rels)
    if data is None or not _xml_member(rels, data):
        return []
    root = _try_xml(data)
    if root is None:
        return []
    parent = part.rsplit("/", 1)[0] if "/" in part else ""
    found: list[tuple[str, str]] = []
    for node in root.iter():
        if _local(node.tag) != "relationship":
            continue
        if (_attr(node, "targetmode") or "").lower() == "external":
            continue
        kind = (_attr(node, "type") or "").rsplit("/", 1)[-1].lower()
        target = _attr(node, "target")
        if not kind or not target:
            continue
        found.append((kind, _join_part(parent, target)))
    return found


def _join_part(parent: str, target: str) -> str:
    pieces = target.split("/") if target.startswith("/") else [*parent.split("/"), *target.split("/")]
    out: list[str] = []
    for piece in pieces:
        if piece in ("", "."):
            continue
        if piece == "..":
            if out:
                out.pop()
            continue
        out.append(piece)
    return "/".join(out).lower()


def _xml_member(name: str, data: bytes) -> bool:
    lowered = name.lower()
    if lowered.endswith((".jpeg", ".jpg", ".png", ".gif", ".bin", ".emf", ".wmf", ".tiff", ".bmp", ".webp")):
        return False
    return b"\x00" not in data[:4096]


def _shared_strings(members: dict[str, bytes]) -> tuple[str, ...]:
    found: list[str] = []
    for name, data in members.items():
        if not name.lower().endswith("sharedstrings.xml") or not _xml_member(name, data):
            continue
        try:
            root = _parse_xml(data.decode("utf-8", errors="replace"))
        except ElementTree.ParseError:
            continue
        for node in root.iter():
            if _local(node.tag) == "si":
                found.append(_element_text(node).strip())
    return tuple(found)


def _xml_rows(root: ElementTree.Element, strings: tuple[str, ...]) -> tuple[list[list[str]], str]:
    rows: list[list[str]] = []
    loose: list[str] = []
    _xml_walk(root, rows, loose, strings)
    return rows, "\n".join(loose)


def _xml_walk(node: ElementTree.Element, rows: list[list[str]], loose: list[str], strings: tuple[str, ...]) -> None:
    name = _local(node.tag)
    if name in _ROW_TAGS:
        cells = _row_cells(node, strings)
        if cells:
            rows.append(cells)
        elif node.text and node.text.strip():
            loose.append(node.text.strip())
        if node.tail and node.tail.strip():
            loose.append(node.tail.strip())
        return
    if name in _BLOCK_TAGS:
        text = _element_text(node).strip()
        if text:
            loose.append(text)
        if node.tail and node.tail.strip():
            loose.append(node.tail.strip())
        return
    if node.text and node.text.strip():
        loose.append(node.text.strip())
    for child in list(node):
        _xml_walk(child, rows, loose, strings)
    if node.tail and node.tail.strip():
        loose.append(node.tail.strip())


def _row_cells(node: ElementTree.Element, strings: tuple[str, ...]) -> list[str]:
    cells: list[str] = []

    def walk(element: ElementTree.Element) -> None:
        for child in list(element):
            if _local(child.tag) in _CELL_TAGS:
                cells.append(_cell_text(child, strings))
            else:
                walk(child)

    walk(node)
    return cells


def _cell_text(cell: ElementTree.Element, strings: tuple[str, ...]) -> str:
    if _attr(cell, "t") == "s" and strings:
        try:
            index = int(_value_text(cell))
        except ValueError:
            return _element_text(cell)
        if 0 <= index < len(strings):
            return strings[index]
    return _element_text(cell)


def _value_text(cell: ElementTree.Element) -> str:
    for node in cell.iter():
        if _local(node.tag) == "v" and node.text:
            return node.text.strip()
    return ""


def _attr(node: ElementTree.Element, name: str) -> str | None:
    for key, value in node.attrib.items():
        if _local(key) == name:
            return value
    return None


def _element_text(node: ElementTree.Element) -> str:
    parts: list[str] = []

    def walk(element: ElementTree.Element) -> None:
        if _local(element.tag) in _BREAK_TAGS | {"p"} and parts and not parts[-1].endswith("\n"):
            parts.append("\n")
        if element.text:
            parts.append(element.text)
        for child in list(element):
            walk(child)
            if child.tail:
                parts.append(child.tail)

    if node.text:
        parts.append(node.text)
    for child in list(node):
        walk(child)
        if child.tail:
            parts.append(child.tail)
    return "".join(parts)


def _local(tag: str) -> str:
    if "}" in tag:
        tag = tag.rsplit("}", 1)[-1]
    return tag.rsplit(":", 1)[-1].lower()


def _join_cells(rows: list[list[str]], loose: str) -> str:
    written = io.StringIO()
    writer = csv.writer(written, lineterminator="\n", quoting=csv.QUOTE_ALL)
    seen: list[str] = []
    for row in rows:
        if len(row) >= 2:
            flat = [" ".join(line.strip() for line in cell.splitlines() if line.strip()) for cell in row]
            writer.writerow(flat)
        for cell in row:
            seen.extend(line.strip() for line in cell.splitlines() if line.strip())
    chunks = [written.getvalue().strip("\n"), "\n".join(seen), loose.strip()]
    return "\n".join(chunk for chunk in chunks if chunk)


def _pdf_visible(text: str) -> str:
    literals = _pdf_operands(text)
    if not literals:
        return text
    return text + "\n" + "\n".join(literals)


def _pdf_operands(text: str) -> list[str]:
    found: list[str] = []
    for match in re.finditer(r"(?i)\)\s*Tj\b", text):
        literal = _string_ending_at(text, match.start())
        if literal is not None:
            found.append(literal)
    for match in re.finditer(r"(?i)\]\s*TJ\b", text):
        line = _tj_line(text, match.start())
        if line:
            found.append(line)
    for match in re.finditer(r"\)\s*['\"]", text):
        literal = _string_ending_at(text, match.start())
        if literal is not None:
            found.append(literal)
    return found


def _tj_line(text: str, end: int) -> str | None:
    start = _array_open(text, end)
    if start is None:
        return None
    parts = _array_strings(text[start + 1 : end])
    if not parts:
        return None
    return _assemble_show(parts)


def _array_open(text: str, close: int) -> int | None:
    index = close - 1
    depth = 0
    while index >= 0:
        char = text[index]
        if char == ")" and not _escaped(text, index):
            index = _literal_open(text, index) - 1
            continue
        if char == ">":
            if index > 0 and text[index - 1] == ">":
                index -= 2
                continue
            index = _hex_open(text, index) - 1
            continue
        if char == "]":
            depth += 1
        elif char == "[":
            if depth == 0:
                return index
            depth -= 1
        index -= 1
    return None


def _literal_open(text: str, close: int) -> int:
    depth = 1
    index = close - 1
    while index >= 0:
        if text[index] == ")" and not _escaped(text, index):
            depth += 1
        elif text[index] == "(" and not _escaped(text, index):
            depth -= 1
            if depth == 0:
                return index
        index -= 1
    return 0


def _hex_open(text: str, close: int) -> int:
    index = text.rfind("<", 0, close)
    if index < 0:
        return 0
    return index


def _array_strings(body: str) -> list[str]:
    found: list[str] = []
    index = 0
    while index < len(body):
        char = body[index]
        if char == "(":
            literal, index = _one_pdf_string(body, index)
            if literal is not None:
                found.append(literal)
            continue
        if char == "<" and not body.startswith("<<", index):
            literal, index = _hex_string(body, index)
            if literal:
                found.append(literal)
            continue
        index += 1
    return found


def _hex_string(body: str, start: int) -> tuple[str | None, int]:
    end = body.find(">", start + 1)
    if end < 0:
        return None, start + 1
    raw = re.sub(r"\s+", "", body[start + 1 : end])
    if len(raw) % 2:
        raw += "0"
    try:
        return bytes.fromhex(raw).decode("latin-1"), end + 1
    except ValueError:
        return None, end + 1


def _assemble_show(parts: list[str]) -> str:
    return "".join(parts)


def _string_ending_at(text: str, close: int) -> str | None:
    depth = 0
    index = close
    while index >= 0:
        if text[index] == ")" and not _escaped(text, index):
            depth += 1
        elif text[index] == "(" and not _escaped(text, index):
            depth -= 1
            if depth == 0:
                literal, _end = _one_pdf_string(text, index)
                return literal
        index -= 1
    return None


def _escaped(text: str, index: int) -> bool:
    slashes = 0
    cursor = index - 1
    while cursor >= 0 and text[cursor] == "\\":
        slashes += 1
        cursor -= 1
    return slashes % 2 == 1


def _one_pdf_string(chunk: str, start: int) -> tuple[str | None, int]:
    chars: list[str] = []
    depth = 1
    index = start + 1
    while index < len(chunk) and depth:
        char = chunk[index]
        if char == "\\":
            if index + 1 >= len(chunk):
                return None, start + 1
            chars.append({"n": "\n", "r": "\r", "t": "\t"}.get(chunk[index + 1], chunk[index + 1]))
            index += 2
            continue
        if char == "(":
            depth += 1
            chars.append(char)
        elif char == ")":
            depth -= 1
            if depth:
                chars.append(char)
        else:
            chars.append(char)
        index += 1
    if depth:
        return None, start + 1
    return "".join(chars), index


@dataclass(frozen=True)
class _Index:
    instruction: str
    spans: tuple[tuple[int, int], ...]
    breaks: tuple[int, ...]
    roles: dict[int, str | None]


def _index(instruction: str) -> _Index:
    spans = _path_spans(instruction)
    breaks = _breaks(instruction, spans)
    return _Index(instruction, tuple(spans), breaks, _bind_roles(instruction, spans, breaks))


def _add_loose_path(paths: list[str], doc: _Index, raw: str, workdir: str) -> None:
    if not Path(raw).suffix or _input_path(doc, raw):
        return
    _add_path(paths, raw, workdir)


def _input_path(doc: _Index, raw: str) -> bool:
    normalized = raw.replace("\\", "/")
    if _OUTPUT_DIR.search(normalized):
        return False
    if _INPUT_DIR.search(normalized):
        return True
    index = doc.instruction.find(raw)
    if index < 0:
        return False
    role = doc.roles.get(index)
    if role == "output":
        return False
    if role == "input":
        return True
    return Path(normalized).suffix.lower() not in _SCORED_SUFFIX


def _bind_roles(instruction: str, spans: list[tuple[int, int]], breaks: tuple[int, ...]) -> dict[int, str | None]:
    roles: dict[int, str | None] = {}
    previous: tuple[int, int] | None = None
    clause = -1
    for start, end in spans:
        origin, limit = _clause_for(breaks, start)
        if origin != clause:
            previous = None
            clause = origin
        role: str | None = None
        if previous is not None:
            role = _closest_role(_strip_parens(instruction[previous[1] : start]), side="before")
            if role is None:
                role = roles.get(previous[0])
        else:
            role = _closest_role(instruction[origin:start], side="before")
            if role is None:
                nxt = _next_in_clause(spans, end, limit)
                stop = limit if nxt is None else nxt
                gap = instruction[end:stop]
                role = _closest_role(gap if nxt is None else _drop_introducer(gap), side="after")
        roles[start] = role
        previous = (start, end)
    return roles


def _path_spans(instruction: str) -> list[tuple[int, int]]:
    spans = [(match.start(1), match.end(1)) for match in _TICK_PATH.finditer(instruction)]
    spans.extend((match.start(), match.end()) for match in _PROSE_PATH.finditer(instruction))
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start < merged[-1][1]:
            continue
        merged.append((start, end))
    return merged


def _breaks(instruction: str, spans: list[tuple[int, int]]) -> tuple[int, ...]:
    points = [0]
    cursor = 0
    span_at = 0
    limit = len(instruction)
    while cursor < limit:
        while span_at < len(spans) and spans[span_at][1] <= cursor:
            span_at += 1
        if span_at < len(spans) and spans[span_at][0] <= cursor:
            cursor = spans[span_at][1]
            continue
        if _clause_break(instruction, cursor):
            points.append(cursor + 1)
        cursor += 1
    points.append(limit)
    return tuple(points)


def _clause_break(instruction: str, pos: int) -> bool:
    char = instruction[pos]
    if char in ";\n":
        return True
    nxt = instruction[pos + 1] if pos + 1 < len(instruction) else ""
    if char not in ".!?":
        return False
    if char == "." and instruction[max(0, pos - 4) : pos + 1].lower().endswith(_ABBREV):
        return False
    prev = instruction[pos - 1] if pos else ""
    if char == "." and prev.isdigit() and nxt.isdigit():
        return False
    return nxt == "" or nxt.isspace()


def _clause_for(breaks: tuple[int, ...], index: int) -> tuple[int, int]:
    lo = 0
    hi = len(breaks) - 1
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if breaks[mid] <= index:
            lo = mid
        else:
            hi = mid
    return breaks[lo], breaks[hi]


def _next_in_clause(spans: list[tuple[int, int]], end: int, limit: int) -> int | None:
    for start, _span_end in spans:
        if start >= end and start < limit:
            return start
    return None


def _strip_parens(text: str) -> str:
    return re.sub(r"\([^)]*\)", " ", text)


def _drop_introducer(text: str) -> str:
    matches = [*_INPUT_CUE.finditer(text), *_OUTPUT_CUE.finditer(text)]
    if not matches:
        return text
    last = max(matches, key=lambda item: item.end())
    if _PUNCT_TAIL.fullmatch(text[last.end() :]):
        return text[: last.start()]
    return text


def _closest_role(text: str, *, side: str) -> str | None:
    best: tuple[int, str] | None = None
    for label, pattern in (("input", _INPUT_CUE), ("output", _OUTPUT_CUE)):
        for match in pattern.finditer(text):
            distance = len(text) - match.end() if side == "before" else match.start()
            if best is None or distance < best[0]:
                best = (distance, label)
    if best is None:
        return None
    return best[1]


def _unit_failures(texts: list[tuple[str, str]], need: UnitNeed, fallback: str) -> tuple[Failure, ...]:
    failures: list[Failure] = []
    seen = False
    expected = _DIMENSIONS.get(need.unit)
    for path, text in texts:
        for symbol, unit in _QUANTITY.findall(text):
            if symbol != need.symbol:
                continue
            seen = True
            actual = _DIMENSIONS.get(unit)
            if expected is None or actual is None or expected != actual:
                detail = f"{need.symbol} declared {unit}, instruction requires {need.unit}"
                failures.append(Failure("units", path, detail))
    if failures:
        return tuple(failures)
    if not seen:
        return (Failure("units", fallback, f"{need.symbol} missing"),)
    return ()


def _residual_failures(texts: list[tuple[str, str]], required: bool, fallback: str) -> tuple[Failure, ...]:
    failures: list[Failure] = []
    found = False
    for path, text in texts:
        for expr in (match.group(1) for match in _EQUATION.finditer(text)):
            found = True
            problem = _residual_problem(expr)
            if problem is not None:
                failures.append(Failure("residual", path, problem))
    if failures:
        return tuple(failures)
    if not found and required:
        return (Failure("residual", fallback, "equation missing"),)
    return ()


def _residual_problem(expr: str) -> str | None:
    found = _read_expr(expr)
    if found is None or found.names or not found.pow_ok:
        return f"equation residual failed: {expr}"
    if found.operators == 0 or not any(abs(item) > _TOL for item in found.numbers):
        bare = found.operators == 0 and found.numbers and abs(found.numbers[0]) > _TOL
        if not bare:
            return f"equation residual is vacuous: {expr}"
    value = _eval_residual(expr)
    if value is None:
        return f"equation residual failed: {expr}"
    if math.isfinite(value.real) and math.isfinite(value.imag) and abs(value.real) <= _TOL and abs(value.imag) <= _TOL:
        return None
    return f"equation residual failed: {expr}"


def _eval_residual(expr: str) -> complex | None:
    box: list[object] = []

    def work() -> None:
        try:
            box.append(complex(N(sympify(expr))))
        except (SympifyError, TypeError, ValueError, OverflowError, ZeroDivisionError) as exc:
            box.append(exc)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(_EVAL_SEC)
    if thread.is_alive() or not box or isinstance(box[0], Exception):
        return None
    value = box[0]
    if isinstance(value, complex):
        return value
    return None


@dataclass
class _Expr:
    names: list[str]
    numbers: list[float]
    operators: int
    pow_ok: bool = True


def _read_expr(expr: str) -> _Expr | None:
    if len(expr) > _MAX_EQUATION or _EXPR_CHARS.fullmatch(expr) is None or "__" in expr:
        return None
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None
    found = _Expr([], [], 0)
    if not _walk(tree, found):
        return None
    return found


def _walk(node: ast.AST, found: _Expr) -> bool:
    if isinstance(node, ast.Expression):
        return _walk(node.body, found)
    if isinstance(node, ast.Constant):
        return _take_number(node, found)
    if isinstance(node, ast.Name):
        return _take_name(node, found)
    if isinstance(node, ast.UnaryOp):
        return isinstance(node.op, ast.UAdd | ast.USub) and _walk(node.operand, found)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add | ast.Sub | ast.Mult | ast.Div | ast.Pow):
        if isinstance(node.op, ast.Pow) and not _power_allowed(node):
            found.pow_ok = False
        found.operators += 1
        return _walk(node.left, found) and _walk(node.right, found)
    return False


def _power_allowed(node: ast.BinOp) -> bool:
    if _contains_pow(node.left):
        return False
    value = _signed_constant(node.right)
    return value is not None and abs(value) <= _MAX_POW


def _contains_pow(node: ast.AST) -> bool:
    if isinstance(node, ast.UnaryOp):
        return _contains_pow(node.operand)
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Pow):
            return True
        return _contains_pow(node.left) or _contains_pow(node.right)
    return False


def _signed_constant(node: ast.AST) -> float | None:
    sign = 1.0
    while isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd | ast.USub):
        if isinstance(node.op, ast.USub):
            sign *= -1
        node = node.operand
    if not isinstance(node, ast.Constant) or isinstance(node.value, bool):
        return None
    if not isinstance(node.value, int | float) or not math.isfinite(float(node.value)):
        return None
    return sign * float(node.value)


def _take_number(node: ast.Constant, found: _Expr) -> bool:
    if isinstance(node.value, bool) or not isinstance(node.value, int | float):
        return False
    if isinstance(node.value, float) and not math.isfinite(node.value):
        return False
    found.numbers.append(float(node.value))
    return True


def _take_name(node: ast.Name, found: _Expr) -> bool:
    if not node.id.isidentifier() or node.id.startswith("_"):
        return False
    found.names.append(node.id)
    return True


def _code_failures(texts: list[tuple[str, str]], need: CodeNeed, fallback: str) -> tuple[Failure, ...]:
    if not math.isfinite(need.lo) or not math.isfinite(need.hi):
        return (Failure("code_column", fallback, f"{need.column} bounds are not finite"),)
    saw = False
    for path, text in texts:
        rows = _table(text, need.column)
        if rows is None:
            continue
        saw = True
        failure = _column_values(path, rows, need)
        if failure is not None:
            return (failure,)
    if not saw:
        return (Failure("code_column", fallback, f"column {need.column} missing"),)
    return ()


def _column_values(path: str, rows: list[list[str]], need: CodeNeed) -> Failure | None:
    index = rows[0].index(need.column)
    if len(rows) == 1:
        return Failure("code_column", path, f"{need.column} missing a value")
    for row in rows[1:]:
        if index >= len(row) or row[index] == "":
            return Failure("code_column", path, f"{need.column} missing a value")
        try:
            value = float(row[index])
        except ValueError:
            return Failure("code_column", path, f"{need.column} value {row[index]} is not a number")
        if not math.isfinite(value):
            return Failure("code_column", path, f"{need.column} is not finite")
        if value < need.lo or value > need.hi:
            shown = f"{need.column}={value:g} outside [{need.lo:g}, {need.hi:g}]"
            return Failure("code_column", path, shown)
    return None


def _table(text: str, column: str) -> list[list[str]] | None:
    rows = _csv_rows(text)
    for index, cells in enumerate(rows):
        if column not in cells or len(cells) < 2:
            continue
        found = [cells]
        width = len(cells)
        for nxt in rows[index + 1 :]:
            if not any(nxt):
                break
            if len(nxt) != width:
                break
            found.append(nxt)
        return found
    return None


def _csv_rows(text: str) -> list[list[str]]:
    rows: list[list[str]] = []
    pending = ""
    for line in text.splitlines():
        if len(line) > _CSV_LIMIT:
            pending = ""
            continue
        pending = f"{pending}\n{line}" if pending else line
        if len(pending) > _CSV_LIMIT or pending.count('"') % 2 == 1:
            if len(pending) > _CSV_LIMIT:
                pending = ""
            continue
        try:
            parsed = next(csv.reader(io.StringIO(pending)), None)
        except csv.Error:
            pending = ""
            continue
        pending = ""
        if parsed:
            rows.append([cell.strip() for cell in parsed])
    return rows


def _objective(texts: list[tuple[str, str]]) -> tuple[tuple[Failure, ...], float | None]:
    failures: list[Failure] = []
    primary: float | None = None
    for index, (path, text) in enumerate(texts):
        value, failure = _one_objective(path, text)
        if failure is not None:
            failures.append(failure)
        elif index == 0:
            primary = value
    return tuple(failures), primary


def _one_objective(path: str, text: str) -> tuple[float | None, Failure | None]:
    found = _OBJECTIVE.findall(text)
    if not found:
        return None, None
    values: list[float] = []
    for raw in found:
        try:
            value = float(raw)
        except ValueError:
            return None, Failure("objective", path, f"objective is not positive: {raw}")
        if not math.isfinite(value) or value <= 0:
            return None, Failure("objective", path, f"objective is not positive: {raw}")
        values.append(value)
    if any(item != values[0] for item in values):
        return None, Failure("objective", path, "objective lines disagree")
    return values[0], None


def _file_type(path: str, data: bytes | None) -> Failure | None:
    if data is None:
        return Failure("file_type", path, "file missing")
    if data in _STAMPS or (Path(path).suffix.lower() == ".json" and data.strip() in {b"{}", b""}):
        return Failure("file_type", path, "placeholder")
    suffix = Path(path).suffix.lower()
    return _FILE_CHECKS.get(suffix, _text)(path, data)


def _pdf(path: str, data: bytes) -> Failure | None:
    if not data.startswith(b"%PDF-"):
        return Failure("file_type", path, "pdf header missing")
    if len(data) < _PDF_MIN or b"%%EOF" not in data or b" obj" not in data:
        return Failure("file_type", path, "pdf structure missing")
    return None


def _office(path: str, data: bytes) -> Failure | None:
    suffix = Path(path).suffix.lower()
    kind = suffix.lstrip(".")
    members = _zip_members(data)
    if members is None:
        return Failure("file_type", path, f"{kind} package unreadable")
    part, token = _OOXML[suffix]
    types = members.get("[Content_Types].xml")
    if types is None or token not in types or part not in members or not members[part]:
        return Failure("file_type", path, f"{kind} content type missing")
    return None


def _ifc(path: str, data: bytes) -> Failure | None:
    if not data.startswith(b"ISO-10303-21"):
        return Failure("file_type", path, "ifc header missing")
    if len(data) < _IFC_MIN or b"DATA;" not in data or b"END-ISO-10303-21" not in data:
        return Failure("file_type", path, "ifc structure missing")
    return None


def _json_file(path: str, data: bytes) -> Failure | None:
    try:
        json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return Failure("file_type", path, "json parse failed")
    return None


def _zip_members(data: bytes) -> dict[str, bytes] | None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            if package.testzip() is not None:
                return None
            members = {info.filename: package.read(info) for info in package.infolist() if not info.is_dir()}
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        RuntimeError,
        ValueError,
        EOFError,
        zlib.error,
        NotImplementedError,
        OSError,
    ):
        return None
    if not members:
        return None
    return members


def _pdf_text(data: bytes) -> str:
    pieces = [data.decode("latin-1", errors="replace")]
    for match in re.finditer(rb"stream\r?\n", data):
        obj_at = data.rfind(b"obj", 0, match.start())
        prior = data[obj_at if obj_at >= 0 else 0 : match.start()]
        if b"FlateDecode" not in prior:
            continue
        start = match.end()
        length = _stream_length(data, prior)
        blob = data[start : start + length] if length is not None else None
        text = _inflate_stream(data, start, blob)
        if text is not None:
            pieces.append(text)
    return "\n".join(pieces)


def _inflate_stream(data: bytes, start: int, blob: bytes | None) -> str | None:
    chunks = [blob] if blob else []
    end = data.find(b"endstream", start)
    if end >= 0:
        chunks.append(data[start:end].rstrip(b"\r\n"))
    for chunk in chunks:
        if not chunk:
            continue
        try:
            return zlib.decompress(chunk).decode("latin-1", errors="replace")
        except zlib.error:
            continue
    return None


def _stream_length(data: bytes, prior: bytes) -> int | None:
    matches = list(re.finditer(rb"/Length\s+(\d+)(?:\s+(\d+)\s+R\b)?", prior))
    if not matches:
        return None
    last = matches[-1]
    number = int(last.group(1))
    generation = last.group(2)
    if generation is None:
        return number
    return _pdf_int_object(data, number, int(generation))


def _pdf_int_object(data: bytes, number: int, generation: int) -> int | None:
    match = re.search(rb"(?<![0-9])%d %d obj\b" % (number, generation), data)
    if match is None:
        return None
    end = data.find(b"endobj", match.end())
    if end < 0:
        return None
    digits = re.search(rb"(\d+)", data[match.end() : end])
    if digits is None:
        return None
    return int(digits.group(1))


def _csv(path: str, data: bytes) -> Failure | None:
    try:
        text = data.decode("utf-8")
        rows = list(csv.reader(io.StringIO(text)))
    except (UnicodeDecodeError, csv.Error):
        return Failure("file_type", path, "csv parse failed")
    if not any(any(cell.strip() for cell in row) for row in rows):
        return Failure("file_type", path, "csv parse failed")
    return None


def _text(path: str, data: bytes) -> Failure | None:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return Failure("file_type", path, "not utf-8 text")
    if not text.strip():
        return Failure("file_type", path, "empty text")
    return None


_FILE_CHECKS = {
    ".pdf": _pdf,
    ".xlsx": _office,
    ".docx": _office,
    ".pptx": _office,
    ".ifc": _ifc,
    ".json": _json_file,
    ".csv": _csv,
}
