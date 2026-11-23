"""Persistent, project-local audit records for AI edit sessions."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4


_SESSION_ID_RE = re.compile(r"^[a-f0-9]{12,32}$")
_AUDIT_LOCK = threading.RLock()


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class AuditStore:
    def __init__(self, project_root: str | Path):
        self.root = (Path(project_root) / ".prisma" / "ai" / "sessions").resolve()

    def new_session_id(self) -> str:
        return uuid4().hex[:20]

    def _session_dir(self, session_id: str) -> Path:
        session = str(session_id or "").strip().lower()
        if not _SESSION_ID_RE.fullmatch(session):
            raise ValueError("AI 会话编号无效")
        return self.root / session

    def audit_path(self, session_id: str) -> Path:
        return self._session_dir(session_id) / "audit.json"

    def create(
        self,
        *,
        project_id: str,
        path: str,
        instruction: str,
        provider: dict,
        base_sha256: str,
        base_size: int,
        snapshot_bytes: bytes,
        snapshot_suffix: str,
        plan: dict,
    ) -> dict:
        session_id = self.new_session_id()
        session_dir = self._session_dir(session_id)
        session_dir.mkdir(parents=True, exist_ok=False)
        snapshot_name = "before" + (
            snapshot_suffix if snapshot_suffix.startswith(".") else "." + snapshot_suffix
            if snapshot_suffix
            else ".deck"
        )
        snapshot_path = session_dir / snapshot_name
        snapshot_path.write_bytes(snapshot_bytes)
        now = utc_now()
        payload = {
            "schema_version": 1,
            "session_id": session_id,
            "project_id": project_id,
            "status": "pending_approval",
            "path": path,
            "instruction": instruction,
            "provider": provider,
            "base_sha256": base_sha256,
            "base_size": base_size,
            "applied_sha256": "",
            "snapshot": snapshot_name,
            "plan": plan,
            "result": None,
            "created_at": now,
            "updated_at": now,
            "events": [
                {"at": now, "type": "planned", "detail": "已生成修改计划"}
            ],
        }
        with _AUDIT_LOCK:
            _write_json(session_dir / "audit.json", payload)
        return payload

    def read(self, session_id: str) -> dict:
        path = self.audit_path(session_id)
        if not path.is_file():
            raise FileNotFoundError("AI 会话不存在")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"AI 审计记录损坏: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("AI 审计记录格式无效")
        return payload

    def update(self, session_id: str, **changes) -> dict:
        with _AUDIT_LOCK:
            payload = self.read(session_id)
            payload.update(changes)
            payload["updated_at"] = utc_now()
            _write_json(self.audit_path(session_id), payload)
            return payload

    def append_event(
        self, session_id: str, event_type: str, detail: str = "", **extra
    ) -> dict:
        with _AUDIT_LOCK:
            payload = self.read(session_id)
            payload.setdefault("events", []).append({
                "at": utc_now(),
                "type": event_type,
                "detail": detail,
                **extra,
            })
            payload["updated_at"] = utc_now()
            _write_json(self.audit_path(session_id), payload)
            return payload

    def snapshot_path(self, session: dict) -> Path:
        session_dir = self._session_dir(str(session.get("session_id") or ""))
        name = str(session.get("snapshot") or "before.deck")
        path = (session_dir / name).resolve()
        try:
            path.relative_to(session_dir)
        except ValueError as exc:
            raise ValueError("AI 快照路径越界") from exc
        if not path.is_file():
            raise FileNotFoundError("AI 修改快照不存在")
        return path
