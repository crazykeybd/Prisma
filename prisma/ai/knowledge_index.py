"""Project-scoped content search for the AI agent.

The index is built on demand from visible project files.  Results contain only
bounded excerpts and provenance metadata; this module never writes project
content or returns whole documents.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from ai.context_refs import (
    DOCX_SUFFIXES,
    XLSX_SUFFIXES,
    _is_text_file,
    _is_visible_project_file,
    _preview_text,
    _relative,
    _sha256_file,
    category_label,
    classify_reference,
    normalize_category,
)


MAX_INDEX_FILES = 1200
MAX_INDEX_FILE_BYTES = 4 * 1024 * 1024
CHUNK_CHARS = 1800
CHUNK_OVERLAP_LINES = 2
MAX_EXCERPT_CHARS = 900
_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")
_WORD_RE = re.compile(r"[a-z0-9_][a-z0-9_.:@/-]*", re.IGNORECASE)
_SENSITIVE_NAME_RE = re.compile(
    r"(?:^|[._-])(?:secret|credential|credentials|password|passwd|"
    r"api[_-]?key|access[_-]?token|private[_-]?key)(?:[._-]|$)",
    re.IGNORECASE,
)
_SKIPPED_FILES = frozenset({
    "ai_connections.json",
    ".env",
    ".env.local",
    "credentials.json",
})


@dataclass(frozen=True)
class KnowledgeChunk:
    path: str
    start_line: int
    end_line: int
    text: str
    category: str
    sha256: str
    size: int


def _supported(path: Path) -> bool:
    suffix = path.suffix.lower()
    return (
        _is_text_file(path)
        or suffix in DOCX_SUFFIXES
        or suffix in XLSX_SUFFIXES
    )


def _safe_to_index(relative: str, path: Path) -> bool:
    name = path.name.lower()
    parts = {part.lower() for part in Path(relative).parts}
    if name in _SKIPPED_FILES or _SENSITIVE_NAME_RE.search(name):
        return False
    if ".prisma" in parts or ".git" in parts:
        return False
    try:
        return path.stat().st_size <= MAX_INDEX_FILE_BYTES
    except OSError:
        return False


def _chunk_lines(
    path: str,
    text: str,
    *,
    category: str,
    sha256: str,
    size: int,
) -> Iterable[KnowledgeChunk]:
    lines = text.splitlines()
    if not lines and text:
        lines = [text]
    if not lines:
        return
    start = 0
    total = len(lines)
    while start < total:
        end = start
        chars = 0
        while end < total:
            addition = len(lines[end]) + 1
            if end > start and chars + addition > CHUNK_CHARS:
                break
            chars += addition
            end += 1
        if end == start:
            end = start + 1
        block = "\n".join(lines[start:end]).strip()
        if block:
            yield KnowledgeChunk(
                path=path,
                start_line=start + 1,
                end_line=end,
                text=block[:CHUNK_CHARS],
                category=category,
                sha256=sha256,
                size=size,
            )
        if end >= total:
            break
        next_start = max(start + 1, end - CHUNK_OVERLAP_LINES)
        if next_start >= end:
            next_start = end
        start = next_start


def _tokenize(value: str) -> list[str]:
    text = str(value or "").lower()
    tokens: list[str] = []
    for match in _CJK_RUN_RE.finditer(text):
        run = match.group(0)
        tokens.extend(run)
        tokens.extend(run[index:index + 2] for index in range(len(run) - 1))
    tokens.extend(
        match.group(0).strip("._-/:@")
        for match in _WORD_RE.finditer(text)
        if match.group(0).strip("._-/:@")
    )
    return tokens


def _chunk_excerpt(text: str, tokens: set[str]) -> str:
    plain = " ".join(str(text or "").split())
    if len(plain) <= MAX_EXCERPT_CHARS:
        return plain
    lower = plain.lower()
    positions = [
        lower.find(token)
        for token in tokens
        if token and lower.find(token) >= 0
    ]
    anchor = min(positions) if positions else 0
    start = max(0, anchor - 220)
    end = min(len(plain), start + MAX_EXCERPT_CHARS)
    start = max(0, end - MAX_EXCERPT_CHARS)
    prefix = "..." if start else ""
    suffix = "..." if end < len(plain) else ""
    return f"{prefix}{plain[start:end]}{suffix}"


def _collect_chunks(root: Path, category: str) -> tuple[list[KnowledgeChunk], int]:
    root = root.resolve()
    category_id = normalize_category(category)
    chunks: list[KnowledgeChunk] = []
    indexed_files = 0
    for path in root.rglob("*"):
        if indexed_files >= MAX_INDEX_FILES:
            break
        if not path.is_file() or not _is_visible_project_file(root, path):
            continue
        relative = _relative(root, path)
        item_category = classify_reference(relative)
        if category_id and item_category != category_id:
            continue
        if not _supported(path) or not _safe_to_index(relative, path):
            continue
        try:
            text = _preview_text(path)
        except (OSError, UnicodeError, KeyError, ValueError):
            continue
        if not text.strip():
            continue
        try:
            size = path.stat().st_size
            fingerprint = _sha256_file(path)
        except OSError:
            continue
        before = len(chunks)
        chunks.extend(_chunk_lines(
            relative,
            text,
            category=item_category,
            sha256=fingerprint,
            size=size,
        ))
        if len(chunks) > before:
            indexed_files += 1
    return chunks, indexed_files


def _bm25_scores(
    chunks: list[KnowledgeChunk],
    query_tokens: list[str],
) -> list[float]:
    docs = [_tokenize(item.text) for item in chunks]
    query = [token for token in query_tokens if token]
    if not docs or not query:
        return [0.0] * len(chunks)
    doc_count = len(docs)
    average_length = sum(len(doc) for doc in docs) / doc_count or 1.0
    document_frequency: dict[str, int] = {}
    for doc in docs:
        for token in set(doc):
            document_frequency[token] = document_frequency.get(token, 0) + 1
    scores: list[float] = []
    k1 = 1.4
    b = 0.75
    for chunk, doc in zip(chunks, docs):
        frequencies: dict[str, int] = {}
        for token in doc:
            frequencies[token] = frequencies.get(token, 0) + 1
        score = 0.0
        for token in set(query):
            frequency = frequencies.get(token, 0)
            if not frequency:
                continue
            df = document_frequency.get(token, 0)
            inverse = math.log(1.0 + (doc_count - df + 0.5) / (df + 0.5))
            denominator = frequency + k1 * (
                1.0 - b + b * len(doc) / average_length
            )
            score += inverse * frequency * (k1 + 1.0) / denominator
        path_lower = chunk.path.lower()
        score += sum(0.8 for token in set(query) if token in path_lower)
        scores.append(score)
    return scores


def search_project_knowledge(
    root: Path,
    query: str,
    *,
    category: str = "",
    limit: int = 8,
) -> dict[str, Any]:
    """Search visible project content and return ranked evidence excerpts."""
    query_text = str(query or "").strip()
    if not query_text:
        return {
            "ok": True,
            "query": "",
            "results": [],
            "indexed_files": 0,
            "indexed_chunks": 0,
        }
    count = max(1, min(int(limit or 8), 30))
    query_tokens = _tokenize(query_text)
    chunks, indexed_files = _collect_chunks(Path(root), category)
    scores = _bm25_scores(chunks, query_tokens)
    ranked = sorted(
        zip(chunks, scores),
        key=lambda item: (-item[1], item[0].path.lower(), item[0].start_line),
    )
    results: list[dict[str, Any]] = []
    token_set = set(query_tokens)
    for chunk, score in ranked:
        if score <= 0:
            continue
        results.append({
            "path": chunk.path,
            "start_line": chunk.start_line,
            "end_line": chunk.end_line,
            "sha256": chunk.sha256,
            "category": chunk.category,
            "category_label": category_label(chunk.category),
            "excerpt": _chunk_excerpt(chunk.text, token_set),
            "score": round(score, 6),
            "size": chunk.size,
        })
        if len(results) >= count:
            break
    return {
        "ok": True,
        "query": query_text,
        "category": normalize_category(category),
        "results": results,
        "indexed_files": indexed_files,
        "indexed_chunks": len(chunks),
    }
