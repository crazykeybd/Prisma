"""Model output cleanup and tolerant JSON extraction."""

from __future__ import annotations

import json
import re
from typing import Any


_THINKING_BLOCK_RE = re.compile(
    r"<(thinking|reasoning|analysis)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_UNCLOSED_THINKING_RE = re.compile(
    r"<(thinking|reasoning|analysis)\b[^>]*>.*$",
    re.IGNORECASE | re.DOTALL,
)
_FENCED_BLOCK_RE = re.compile(
    r"```(?:json|javascript|js)?\s*(.*?)```",
    re.IGNORECASE | re.DOTALL,
)


def clean_model_content(value: Any) -> str:
    """Remove model-only reasoning blocks and surrounding whitespace."""
    text = "" if value is None else str(value)
    text = _THINKING_BLOCK_RE.sub("", text)
    text = _UNCLOSED_THINKING_RE.sub("", text)
    return text.strip()


def _json_candidates(text: str):
    for match in _FENCED_BLOCK_RE.finditer(text):
        candidate = match.group(1).strip()
        if candidate:
            yield candidate
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        yield text[start:end + 1].strip()
    if text.startswith("[") or text.startswith("{"):
        yield text


def extract_json_object(value: Any) -> dict[str, Any]:
    """Extract one JSON object from plain, fenced, or lightly wrapped text."""
    text = clean_model_content(value)
    if not text:
        raise ValueError("模型未返回 JSON 内容")
    decoder = json.JSONDecoder()
    errors: list[str] = []
    seen: set[str] = set()
    for candidate in _json_candidates(text):
        if candidate in seen:
            continue
        seen.add(candidate)
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError as exc:
            errors.append(str(exc))
            payload = None
        if isinstance(payload, dict):
            return payload
        if payload is not None:
            errors.append("顶层必须是 JSON 对象")
        for index, character in enumerate(candidate):
            if character != "{":
                continue
            try:
                payload, _ = decoder.raw_decode(candidate[index:])
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                return payload
    detail = errors[0] if errors else "未找到 JSON 对象"
    raise ValueError(f"模型返回的 JSON 无法解析: {detail}")
