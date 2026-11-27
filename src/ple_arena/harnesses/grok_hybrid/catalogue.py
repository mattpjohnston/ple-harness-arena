"""BM25 pruning for an MCP tool catalogue.

A task can ship hundreds of tool definitions, about 500 KB. Each model call
should carry the tools that match the current step, plus one search tool the
model can use when the ranking misses.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

KEEP_LIMIT = 8
_K1 = 1.2
_B = 0.75
SEARCH_NAME = "search_catalogue"
_TOKEN = re.compile(r"[a-z0-9]+")
_SEARCH_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {"query": {"type": "string", "description": "Keywords for the tool you need."}},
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


def prune_catalogue(entries: tuple[CatalogueTool, ...] | list[CatalogueTool], query: str) -> PrunedCatalogue:
    """Rank `entries` against `query` and return the OpenAI tool defs to send."""
    full = tuple(_openai_tool(entry.name, entry.description, entry.parameters) for entry in entries)
    full_bytes = _bytes(full)
    if not entries:
        return PrunedCatalogue((), (), 0, 0, False)
    scored = _rank(entries, query)
    kept = [entry for entry, score in scored if score > 0][:KEEP_LIMIT]
    for entry in entries:
        if entry.name.lower() in query.lower() and all(item.name != entry.name for item in kept):
            kept.append(entry)
    selected = tuple(_openai_tool(entry.name, entry.description, entry.parameters) for entry in kept)
    search = _openai_tool(
        SEARCH_NAME,
        "Search the MCP catalogue by keywords and return matching tool names.",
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


def search_hits(entries: tuple[CatalogueTool, ...] | list[CatalogueTool], query: str, limit: int = KEEP_LIMIT) -> str:
    """Short text for a search_catalogue call. Names and one line each, not the full schemas."""
    ranked = [entry for entry, score in _rank(entries, query) if score > 0][:limit]
    if not ranked:
        return "No catalogue tool matched."
    lines = [f"{entry.name}: {entry.description[:240]}" for entry in ranked]
    return "\n".join(lines)


def _rank(entries: tuple[CatalogueTool, ...] | list[CatalogueTool], query: str) -> list[tuple[CatalogueTool, float]]:
    docs = [_tokens(f"{entry.name} {entry.description}") for entry in entries]
    scores = _bm25(docs, _tokens(query))
    order = sorted(range(len(entries)), key=lambda index: scores[index], reverse=True)
    return [(entries[index], scores[index]) for index in order]


def _tokens(text: str) -> list[str]:
    return [token for token in _TOKEN.findall(text.lower()) if len(token) > 1]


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
