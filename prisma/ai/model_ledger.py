"""Append-only model call ledger and usage summaries.

The ledger stores operational metadata only.  It deliberately excludes model
prompts, responses, API keys, and authorization headers so it can be retained
for cost diagnostics without duplicating project content.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_LOCK_TIMEOUT_SEC = 8.0
_LOCK_STALE_SEC = 45.0
_ALLOWED_FIELDS = frozenset({
    "created_at",
    "scenario",
    "provider",
    "model",
    "session_id",
    "turn_id",
    "input_chars",
    "output_chars",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "token_source",
    "duration_ms",
    "ok",
    "error_code",
    "tool_call_count",
})


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def estimate_tokens(value: Any) -> int:
    """Estimate tokens for mixed Chinese and non-Chinese text."""
    text = "" if value is None else str(value)
    if not text:
        return 0
    cjk_count = len(_CJK_RE.findall(text))
    other_count = max(0, len(text) - cjk_count)
    return max(1, math.ceil(cjk_count / 1.7 + other_count / 4.0))


def normalize_usage(payload: Any) -> dict[str, int]:
    """Normalize common OpenAI-compatible token usage field names."""
    if not isinstance(payload, dict):
        return {}

    def integer(*names: str) -> int:
        for name in names:
            raw = payload.get(name)
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value >= 0:
                return value
        return 0

    input_tokens = integer("prompt_tokens", "input_tokens")
    output_tokens = integer("completion_tokens", "output_tokens")
    total_tokens = integer("total_tokens")
    if not total_tokens and (input_tokens or output_tokens):
        total_tokens = input_tokens + output_tokens
    if not (input_tokens or output_tokens or total_tokens):
        return {}
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
    }


class _LedgerLock:
    def __init__(self, path: Path):
        self.path = path
        self.handle: int | None = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + _LOCK_TIMEOUT_SEC
        while True:
            try:
                self.handle = os.open(
                    self.path,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
                os.write(self.handle, str(os.getpid()).encode("ascii"))
                return self
            except FileExistsError:
                try:
                    age = time.time() - self.path.stat().st_mtime
                    if age > _LOCK_STALE_SEC:
                        self.path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError("模型计量日志锁等待超时")
                time.sleep(0.025)

    def __exit__(self, exc_type, exc, traceback):
        if self.handle is not None:
            os.close(self.handle)
            self.handle = None
        self.path.unlink(missing_ok=True)
        return False


def _lock_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.lock")


def record_model_call(
    ledger_path: str | Path | None,
    record: dict[str, Any],
) -> dict[str, Any]:
    """Append one sanitized call record. Logging failures never raise."""
    if ledger_path is None or not isinstance(record, dict):
        return {"ok": False, "skipped": True}
    path = Path(ledger_path)
    payload = {
        key: value for key, value in record.items()
        if key in _ALLOWED_FIELDS
    }
    payload.setdefault("created_at", _utc_now())
    payload.setdefault("scenario", "unknown")
    payload.setdefault("provider", "unknown")
    payload.setdefault("model", "")
    payload.setdefault("session_id", "")
    payload.setdefault("turn_id", "")
    payload.setdefault("input_chars", 0)
    payload.setdefault("output_chars", 0)
    payload.setdefault("input_tokens", 0)
    payload.setdefault("output_tokens", 0)
    payload.setdefault("total_tokens", 0)
    payload.setdefault("token_source", "estimated")
    payload.setdefault("duration_ms", 0)
    payload.setdefault("ok", False)
    payload.setdefault("error_code", "")
    payload.setdefault("tool_call_count", 0)
    line = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
    ) + "\n"
    try:
        with _LedgerLock(_lock_path(path)):
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
    except (OSError, TimeoutError):
        return {"ok": False, "skipped": True}
    return {"ok": True, "record": payload}


def _read_records(ledger_path: str | Path | None) -> list[dict[str, Any]]:
    if ledger_path is None:
        return []
    path = Path(ledger_path)
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        handle = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return []
    with handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                records.append(item)
    return records


def query_model_calls(
    ledger_path: str | Path | None,
    *,
    scenario: str = "",
    session_id: str = "",
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Return filtered model calls, newest first."""
    count = max(1, min(int(limit or 100), 1000))
    scenario_value = str(scenario or "").strip()
    session_value = str(session_id or "").strip()
    records = [
        item for item in _read_records(ledger_path)
        if (not scenario_value or item.get("scenario") == scenario_value)
        and (not session_value or item.get("session_id") == session_value)
    ]
    records.sort(
        key=lambda item: str(item.get("created_at") or ""),
        reverse=True,
    )
    return records[:count]


def _number(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def summarize_model_calls(
    ledger_path: str | Path | None,
    *,
    scenario: str = "",
    session_id: str = "",
) -> dict[str, Any]:
    """Aggregate call count, failures, latency, and token usage."""
    scenario_value = str(scenario or "").strip()
    session_value = str(session_id or "").strip()
    records = [
        item for item in _read_records(ledger_path)
        if (not scenario_value or item.get("scenario") == scenario_value)
        and (not session_value or item.get("session_id") == session_value)
    ]
    by_scenario: dict[str, dict[str, Any]] = {}
    by_session: dict[str, dict[str, Any]] = {}

    def blank() -> dict[str, Any]:
        return {
            "calls": 0,
            "successes": 0,
            "failures": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "duration_ms": 0,
        }

    total = blank()
    for item in records:
        ok = item.get("ok") is True
        input_tokens = _number(item.get("input_tokens"))
        output_tokens = _number(item.get("output_tokens"))
        total_tokens = _number(item.get("total_tokens"))
        duration_ms = _number(item.get("duration_ms"))
        scenario_key = str(item.get("scenario") or "unknown")
        session_key = str(item.get("session_id") or "")
        buckets = [total]
        buckets.append(by_scenario.setdefault(scenario_key, blank()))
        if session_key:
            buckets.append(by_session.setdefault(session_key, blank()))
        for bucket in buckets:
            bucket["calls"] += 1
            bucket["successes" if ok else "failures"] += 1
            bucket["input_tokens"] += input_tokens
            bucket["output_tokens"] += output_tokens
            bucket["total_tokens"] += total_tokens
            bucket["duration_ms"] += duration_ms

    for bucket in [total, *by_scenario.values(), *by_session.values()]:
        calls = bucket["calls"]
        bucket["average_duration_ms"] = (
            round(bucket["duration_ms"] / calls) if calls else 0
        )
        bucket["success_rate"] = (
            round(bucket["successes"] / calls, 4) if calls else 0
        )
    return {
        "ok": True,
        "total": total,
        "by_scenario": by_scenario,
        "by_session": by_session,
    }
