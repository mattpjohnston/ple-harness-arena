"""BM25 pruning for an MCP tool catalogue.

A task can ship hundreds of tool definitions, about 500 KB. Each model call
should carry the tools that match the current step, plus one search tool the
model can use when the ranking misses.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

KEEP_LIMIT = 8
_K1 = 1.2
_B = 0.75
SEARCH_NAME = "search_catalogue"
_TOKEN = re.compile(r"[a-z0-9]+")
_CAMEL_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])|([A-Z]+)([A-Z][a-z])")
_SEARCH_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "Keywords for the tool you need."},
        "offset": {"type": "integer", "description": "Skip this many hits. Use it to page the list."},
    },
    "required": ["query"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class CatalogueTool:
    name: str
    description: str
    parameters: dict[str, Any]
    server_name: str
    server_url: str


@dataclass(frozen=True)
class PrunedCatalogue:
    tools: tuple[dict[str, Any], ...]
    kept_names: tuple[str, ...]
    full_bytes: int
    sent_bytes: int
    used_search: bool


_NAME_LIMIT = 64


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", name)


def public_name(entry: CatalogueTool) -> str:
    """OpenAI function name before collision suffixes. Built-in names stay unprefixed."""
    return f"mcp_{_safe(entry.server_name)}__{_safe(entry.name)}"


def public_names(entries: Sequence[CatalogueTool]) -> dict[int, str]:
    """Unique function names of at most 64 characters, in catalogue order."""
    used: set[str] = set()
    assigned: dict[int, str] = {}
    for entry in entries:
        base = public_name(entry)
        candidate = base[:_NAME_LIMIT]
        number = 2
        while candidate in used:
            suffix = f"_{number}"
            candidate = f"{base[: _NAME_LIMIT - len(suffix)]}{suffix}"
            number += 1
        used.add(candidate)
        assigned[id(entry)] = candidate
    return assigned


def prune_catalogue(
    entries: tuple[CatalogueTool, ...] | list[CatalogueTool],
    query: str,
    *,
    pinned: tuple[str, ...] = (),
) -> PrunedCatalogue:
    """Rank `entries` against `query` and return the OpenAI tool defs to send."""
    names = public_names(entries)
    full = tuple(_openai_tool(names[id(entry)], entry.description, entry.parameters) for entry in entries)
    full_bytes = _bytes(full)
    if not entries:
        return PrunedCatalogue((), (), 0, 0, False)
    scored = _rank(entries, query)
    kept = [entry for entry, score in scored if score > 0][:KEEP_LIMIT]
    for entry in entries:
        shown = names[id(entry)]
        named = _name_in_query(entry.name, query) or entry.name in pinned or shown in pinned
        if named and all(names[id(item)] != shown for item in kept):
            kept.append(entry)
    selected = tuple(_openai_tool(names[id(entry)], entry.description, entry.parameters) for entry in kept)
    search = _openai_tool(
        SEARCH_NAME,
        "Search the MCP catalogue by keywords and return matching tool names, or page the full list.",
        _SEARCH_PARAMETERS,
    )
    sent = (*selected, search)
    return PrunedCatalogue(
        tools=sent,
        kept_names=tuple(entry.name for entry in kept),
        full_bytes=full_bytes,
        sent_bytes=_bytes(sent),
        used_search=True,
    )


def search_hits(
    entries: tuple[CatalogueTool, ...] | list[CatalogueTool],
    query: str,
    limit: int = KEEP_LIMIT,
    offset: int = 0,
) -> str:
    """One page of catalogue hits. Each line has the public name, the raw name, and the schema."""
    names = public_names(entries)
    start = max(0, offset)
    ranked = [entry for entry, score in _rank(entries, query) if score > 0]
    if not ranked:
        page = list(entries)[start : start + limit]
        if not page:
            return "No catalogue tool matched."
        lines = ["No keyword match. Listing tools.", *(_hit_line(entry, names[id(entry)]) for entry in page)]
        return "\n".join(lines)
    page = ranked[start : start + limit]
    if not page:
        return "No catalogue tool matched."
    return "\n".join(_hit_line(entry, names[id(entry)]) for entry in page)


def _hit_line(entry: CatalogueTool, shown: str) -> str:
    return (
        f"{shown} public={shown} name={entry.name}: {entry.description[:240]} schema={_schema_brief(entry.parameters)}"
    )


def _schema_brief(parameters: dict[str, Any]) -> str:
    props = parameters.get("properties")
    if not isinstance(props, dict) or not props:
        return "{}"
    bits: list[str] = []
    for key, spec in list(props.items())[:12]:
        kind = spec.get("type") if isinstance(spec, dict) else None
        bits.append(f"{key}:{kind}" if isinstance(kind, str) else str(key))
    return ",".join(bits)


def _name_in_query(name: str, query: str) -> bool:
    if not name:
        return False
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", query, re.IGNORECASE) is not None


def _document(entry: CatalogueTool) -> str:
    parts = [entry.name, entry.description, entry.server_name, _schema_brief(entry.parameters)]
    props = entry.parameters.get("properties")
    if isinstance(props, dict):
        for key, spec in props.items():
            parts.append(str(key))
            if isinstance(spec, dict) and isinstance(spec.get("description"), str):
                parts.append(spec["description"])
    return " ".join(parts)


def _rank(entries: tuple[CatalogueTool, ...] | list[CatalogueTool], query: str) -> list[tuple[CatalogueTool, float]]:
    docs = [_tokens(_document(entry)) for entry in entries]
    scores = _bm25(docs, _tokens(query))
    order = sorted(range(len(entries)), key=lambda index: scores[index], reverse=True)
    return [(entries[index], scores[index]) for index in order]


def _tokens(text: str) -> list[str]:
    def split_camel(match: re.Match[str]) -> str:
        left = match.group(1) or match.group(3)
        right = match.group(2) or match.group(4)
        return f"{left} {right}"

    split = _CAMEL_BOUNDARY.sub(split_camel, text)
    return [token for token in _TOKEN.findall(split.lower()) if len(token) > 1]


def _bm25(docs: list[list[str]], query: list[str]) -> list[float]:
    count = len(docs)
    if count == 0 or not query:
        return [0.0] * count
    average = sum(len(doc) for doc in docs) / count
    if average <= 0:
        average = 1.0
    document_frequency: dict[str, int] = {}
    for doc in docs:
        for term in set(doc):
            document_frequency[term] = document_frequency.get(term, 0) + 1
    scores: list[float] = []
    for doc in docs:
        frequency: dict[str, int] = {}
        for term in doc:
            frequency[term] = frequency.get(term, 0) + 1
        score = 0.0
        for term in query:
            seen = frequency.get(term)
            if seen is None:
                continue
            df = document_frequency[term]
            idf = math.log(1.0 + (count - df + 0.5) / (df + 0.5))
            denom = seen + _K1 * (1.0 - _B + _B * len(doc) / average)
            score += idf * (seen * (_K1 + 1.0)) / denom
        scores.append(score)
    return scores


def _openai_tool(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": parameters},
    }


def _bytes(tools: tuple[dict[str, Any], ...]) -> int:
    return len(json.dumps(tools).encode())
