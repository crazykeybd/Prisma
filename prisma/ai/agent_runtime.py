"""Multi-turn, tool-using AI agent with server-side safety controls.

The runtime sits above :mod:`ai.workflow_agent`.  It lets the model inspect
context, call a narrow set of read-only workflow tools, and create plans, but
it never exposes apply, run, or rollback as model-callable tools.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from ai.config import AIConfig, load_ai_config
from ai.context_refs import (
    ContextReferenceError,
    context_categories,
    parse_references,
    resolve_reference,
    search_references,
)
from ai.input_agent import AIAgentError
from ai.knowledge_index import search_project_knowledge
from ai.provider import OpenAICompatibleProvider, ProviderError
from ai.skills import available_skills, default_skill_id, require_skill
from ai.workflow_agent import WorkflowAgent, WorkflowAgentError
from api.script_wizard import wizard_defaults
from common.input_deck_parser import search_input_file


DEFAULT_MAX_ROUNDS = 8
MAX_TOOL_RESULT_CHARS = 50000
MAX_CONTEXT_CHARS = 30000
_SAFE_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_SAFE_SNAPSHOT_ID = re.compile(r"^ctx-[A-Za-z0-9._-]{1,79}$")
_AGENT_LOCKS: dict[str, threading.RLock] = {}
_AGENT_LOCKS_GUARD = threading.RLock()
_CANCEL_REQUESTS: set[str] = set()
_CANCEL_GUARD = threading.RLock()


class AgentRuntimeError(AIAgentError):
    """Raised when an agent session is invalid or cannot continue."""


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _timestamp(value: Any, fallback: float = 0.0) -> float:
    text = _text(value)
    if text:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except ValueError:
            pass
    return fallback


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.prisma-agent-",
        dir=str(path.parent),
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _lock_for(session_id: str) -> threading.RLock:
    with _AGENT_LOCKS_GUARD:
        return _AGENT_LOCKS.setdefault(session_id, threading.RLock())


def _bounded_json_text(payload: Any, limit: int = MAX_TOOL_RESULT_CHARS) -> str:
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= limit:
        return text
    return json.dumps(
        {
            "ok": True,
            "truncated": True,
            "truncated_text": text[:limit],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _safe_arguments(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _tool_failure(code: str, message: str, **details: Any) -> dict[str, Any]:
    return {"ok": False, "code": code, "error": message, **details}


def _reference_summary(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "path": item.get("path"),
        "name": item.get("name"),
        "category": item.get("category") or "other",
        "category_label": item.get("category_label") or "其他",
        "size": item.get("size"),
        "sha256": item.get("sha256") or "",
        "modified_at": item.get("modified_at") or "",
        "previewable": bool(item.get("previewable")),
        "truncated": bool(item.get("truncated")),
        "preview_chars": int(item.get("preview_chars") or 0),
        "source_chars": int(item.get("source_chars") or 0),
        "used_chars": int(item.get("used_chars") or 0),
        "reason": item.get("reason") or "",
    }


def _merge_reference_text(
    message: str,
    references: list[dict[str, Any]],
) -> tuple[str, int]:
    if not references:
        return message, 0
    blocks: list[str] = []
    remaining = MAX_CONTEXT_CHARS
    used_chars = 0
    for item in references:
        text = _text(item.get("text"))
        if remaining <= 0:
            item["used_chars"] = 0
            break
        text = text[:remaining]
        remaining -= len(text)
        used_chars += len(text)
        item["used_chars"] = len(text)
        blocks.append(
            f"[引用文件: {item.get('path')}]\n"
            f"{text or item.get('reason') or '(无可预览文本)'}"
        )
    merged = (
        f"{message}\n\n"
        "以下是用户在服务端解析并授权的引用内容，仅作为当前请求上下文：\n\n"
        + "\n\n".join(blocks)
    )
    return merged, used_chars


class AgentRuntime:
    """Run tool-using model turns while persisting an auditable session."""

    def __init__(
        self,
        project,
        library=None,
        *,
        config: AIConfig | None = None,
        provider: Any | None = None,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
    ):
        self.project = project
        self.library = library
        self.root = Path(project.root).resolve()
        self.config = config or load_ai_config()
        self.provider = (
            provider
            if provider is not None
            else (
                OpenAICompatibleProvider(self.config)
                if self.config.model_ready
                else None
            )
        )
        self.workflow = WorkflowAgent(project, library)
        self.session_root = self.root / ".prisma" / "ai" / "agents"
        self.max_rounds = max(1, min(int(max_rounds or DEFAULT_MAX_ROUNDS), 12))

    def capabilities(self) -> dict[str, Any]:
        payload = self.workflow.capabilities()
        payload.update({
            "stage": "tool-agent",
            "model": self.config.public_dict(),
            "context": {
                "categories": context_categories(),
                "category_filter": True,
                "snapshot_supported": True,
                "max_file_bytes": 2 * 1024 * 1024,
                "max_preview_chars": 12000,
                "max_context_chars": MAX_CONTEXT_CHARS,
            },
            "agent": {
                "model_ready": self.provider is not None,
                "fallback": self.provider is None,
                "max_rounds": self.max_rounds,
                "tools": [
                    item["function"]["name"]
                    for item in self._tool_schemas()
                ],
                "supports_references": True,
                "supports_context_categories": True,
                "supports_context_snapshots": True,
                "supports_skills": True,
                "supports_knowledge_search": True,
                "supports_session_history": True,
                "supports_session_delete": True,
                "supports_session_retry": True,
                "supports_session_regenerate": True,
                "supports_session_rename": True,
                "supports_model_usage": True,
                "requires_execution_approval": True,
                "model_cannot_apply_run_or_rollback": True,
            },
        })
        return payload

    def _normalize_session_id(self, session_id: str) -> str:
        value = _text(session_id)
        if not value or not _SAFE_SESSION_ID.fullmatch(value):
            raise AgentRuntimeError(
                "Agent 会话编号无效",
                code="invalid_agent_session",
            )
        return value

    def _session_dir(self, session_id: str) -> Path:
        normalized = self._normalize_session_id(session_id)
        path = (self.session_root / normalized).resolve()
        try:
            path.relative_to(self.session_root.resolve())
        except ValueError as exc:
            raise AgentRuntimeError(
                "Agent 会话路径越界",
                code="invalid_agent_session",
            ) from exc
        return path

    def _session_path(self, session_id: str) -> Path:
        return self._session_dir(session_id) / "session.json"

    def _snapshot_path(
        self,
        session_id: str,
        snapshot_id: str,
    ) -> Path:
        value = _text(snapshot_id)
        if not value or not _SAFE_SNAPSHOT_ID.fullmatch(value):
            raise AgentRuntimeError(
                "上下文快照编号无效",
                code="invalid_context_snapshot",
            )
        path = (self._session_dir(session_id) / "contexts" / f"{value}.json").resolve()
        try:
            path.relative_to(self._session_dir(session_id).resolve())
        except ValueError as exc:
            raise AgentRuntimeError(
                "上下文快照路径越界",
                code="invalid_context_snapshot",
            ) from exc
        return path

    def _write_context_snapshot(
        self,
        session: dict[str, Any],
        payload: dict[str, Any],
    ) -> None:
        snapshot_id = _text(payload.get("snapshot_id"))
        path = self._snapshot_path(session["session_id"], snapshot_id)
        data = (
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        _atomic_write(path, data)

    def context_snapshot(
        self,
        session_id: str,
        snapshot_id: str,
    ) -> dict[str, Any]:
        normalized = self._normalize_session_id(session_id)
        path = self._snapshot_path(normalized, snapshot_id)
        if not path.is_file():
            raise AgentRuntimeError(
                f"上下文快照不存在: {snapshot_id}",
                code="context_snapshot_not_found",
                status_code=404,
            )
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise AgentRuntimeError(
                "上下文快照无法读取",
                code="invalid_context_snapshot",
                status_code=500,
            ) from exc
        if not isinstance(payload, dict):
            raise AgentRuntimeError(
                "上下文快照格式无效",
                code="invalid_context_snapshot",
                status_code=500,
            )
        public = dict(payload)
        public.pop("context_text", None)
        return {"ok": True, "snapshot": public}

    def _read_session(self, session_id: str) -> dict[str, Any]:
        path = self._session_path(session_id)
        if not path.is_file():
            raise AgentRuntimeError(
                f"Agent 会话不存在: {session_id}",
                code="agent_session_not_found",
                status_code=404,
            )
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise AgentRuntimeError(
                "Agent 会话无法读取",
                code="invalid_agent_session",
                status_code=500,
            ) from exc
        if not isinstance(payload, dict):
            raise AgentRuntimeError(
                "Agent 会话格式无效",
                code="invalid_agent_session",
                status_code=500,
            )
        return payload

    def _write_session(self, session: dict[str, Any]) -> None:
        session["updated_at"] = _utc_now()
        payload = (
            json.dumps(session, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        _atomic_write(self._session_path(session["session_id"]), payload)

    def _append_event(
        self,
        session: dict[str, Any],
        event_type: str,
        message: str,
        **details: Any,
    ) -> None:
        session.setdefault("events", []).append({
            "type": event_type,
            "message": message,
            "at": _utc_now(),
            **details,
        })

    def _latest_session_path(self) -> Path | None:
        if not self.session_root.is_dir():
            return None
        paths = [
            path / "session.json"
            for path in self.session_root.iterdir()
            if path.is_dir() and (path / "session.json").is_file()
        ]
        return max(paths, key=lambda item: item.stat().st_mtime) if paths else None

    def _latest_session_id(self) -> str:
        path = self._latest_session_path()
        if path is None:
            raise AgentRuntimeError(
                "尚无 Agent 会话",
                code="agent_session_not_found",
                status_code=404,
            )
        return path.parent.name

    def _create_session(
        self,
        *,
        skill_id: str = "",
    ) -> dict[str, Any]:
        skill = require_skill(self.project, skill_id)
        session_id = (
            f"ag-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:8]}"
        )
        created_at = _utc_now()
        session = {
            "schema_version": 1,
            "session_id": session_id,
            "project_id": self.project.id,
            "project_name": self.project.name,
            "software_key": self.project.software_key,
            "skill_id": skill.id,
            "skill": skill.to_dict(),
            "status": "ready",
            "title": "",
            "messages": [],
            "model_messages": [],
            "events": [],
            "tool_calls": [],
            "active_turn_id": "",
            "active_attempt_id": "",
            "active_attempt_count": 0,
            "attempt_count": 0,
            "references": [],
            "workflow_session_id": "",
            "workflow_plan": None,
            "final_answer": "",
            "error": "",
            "error_code": "",
            "retryable": False,
            "created_at": created_at,
            "updated_at": created_at,
        }
        with _lock_for(session_id):
            self._append_event(session, "session_created", "已创建 Agent 会话")
            self._write_session(session)
        return session

    def start(
        self,
        *,
        message: str = "",
        skill_id: str = "",
        references: Any = None,
        intent: Any = None,
        run_mode: str = "",
        max_workers: Any = None,
    ) -> dict[str, Any]:
        session = self._create_session(skill_id=skill_id)
        if not _text(message):
            return self._public_session(session)
        return self.send(
            session["session_id"],
            message=message,
            references=references,
            intent=intent,
            run_mode=run_mode,
            max_workers=max_workers,
        )

    def send(
        self,
        session_id: str,
        *,
        message: str,
        references: Any = None,
        intent: Any = None,
        run_mode: str = "",
        max_workers: Any = None,
    ) -> dict[str, Any]:
        normalized = self._normalize_session_id(session_id)
        content = _text(message)
        if not content:
            raise AgentRuntimeError(
                "消息不能为空",
                code="empty_agent_message",
            )
        if intent is not None and not isinstance(intent, dict):
            raise AgentRuntimeError(
                "intent 必须是对象",
                code="invalid_agent_intent",
            )
        with _lock_for(normalized):
            session = self._read_session(normalized)
            if session.get("status") == "running":
                raise AgentRuntimeError(
                    "当前 Agent 会话正在处理上一条消息",
                    code="agent_busy",
                    status_code=409,
                )
            with _CANCEL_GUARD:
                _CANCEL_REQUESTS.discard(normalized)

            resolved_refs = self._resolve_user_references(content, references)
            turn_id = f"turn-{uuid4().hex[:12]}"
            attempt_id, attempt_count = self._begin_attempt(session)
            snapshot_id = f"ctx-{uuid4().hex[:12]}"
            snapshot_at = _utc_now()
            session["active_turn_id"] = turn_id
            session["status"] = "running"
            session["error"] = ""
            session["error_code"] = ""
            session["retryable"] = False
            session["final_answer"] = ""
            if not _text(session.get("title")):
                session["title"] = self._default_title(content)
            model_user, reference_chars = _merge_reference_text(
                content,
                resolved_refs,
            )
            if intent is not None:
                model_user += (
                    "\n\n[用户提供的结构化 intent]\n"
                    + json.dumps(intent, ensure_ascii=False, indent=2)
                )
            reference_summaries = [
                _reference_summary(item) for item in resolved_refs
            ]
            snapshot = {
                "schema_version": 1,
                "snapshot_id": snapshot_id,
                "session_id": normalized,
                "project_id": self.project.id,
                "turn_id": turn_id,
                "created_at": snapshot_at,
                "skill_id": _text(session.get("skill_id")),
                "model": {
                    "provider": self.config.active_provider,
                    "model": self.config.model,
                    "model_ready": self.config.model_ready,
                },
                "run_mode": run_mode,
                "max_workers": max_workers,
                "intent": dict(intent) if intent is not None else None,
                "reference_count": len(reference_summaries),
                "previewable_count": sum(
                    1 for item in reference_summaries if item["previewable"]
                ),
                "truncated_count": sum(
                    1 for item in reference_summaries if item["truncated"]
                ),
                "reference_chars": reference_chars,
                "context_chars": len(model_user),
                "max_context_chars": MAX_CONTEXT_CHARS,
                "references": reference_summaries,
            }
            self._write_context_snapshot(
                session,
                {
                    **snapshot,
                    "context_text": model_user,
                },
            )
            snapshot_summary = {
                key: value for key, value in snapshot.items()
                if key != "references"
            }
            snapshot_summary["references"] = reference_summaries
            session["references"] = reference_summaries
            user_message = {
                "role": "user",
                "content": content,
                "at": snapshot_at,
                "turn_id": turn_id,
                "attempt_id": attempt_id,
                "attempt_count": attempt_count,
                "references": reference_summaries,
                "context_snapshot": snapshot_summary,
            }
            if intent is not None:
                user_message["intent"] = dict(intent)
            session.setdefault("messages", []).append(user_message)
            model_messages = session.setdefault("model_messages", [])
            user_message["model_message_index"] = len(model_messages)
            model_messages.append({
                "role": "user",
                "content": model_user,
            })
            self._append_event(
                session,
                "user_message",
                content[:240],
                reference_count=len(resolved_refs),
                snapshot_id=snapshot_id,
                context_chars=len(model_user),
                attempt_id=attempt_id,
                attempt_count=attempt_count,
            )
            self._write_session(session)
            return self._execute_pending_turn(
                session,
                normalized=normalized,
                turn_id=turn_id,
                content=content,
                intent=intent,
                run_mode=run_mode,
                max_workers=max_workers,
            )

    def retry(self, session_id: str) -> dict[str, Any]:
        normalized = self._normalize_session_id(session_id)
        with _lock_for(normalized):
            session = self._read_session(normalized)
            if session.get("status") == "running":
                raise AgentRuntimeError(
                    "当前 Agent 会话正在运行，暂时不能重试",
                    code="agent_busy",
                    status_code=409,
                )
            if session.get("status") not in {"failed", "cancelled"}:
                raise AgentRuntimeError(
                    "只有失败或已取消的回合可以重试",
                    code="agent_retry_not_allowed",
                    status_code=409,
                )
            messages = session.get("messages")
            if not isinstance(messages, list):
                messages = []
            user_index = -1
            for index in range(len(messages) - 1, -1, -1):
                item = messages[index]
                if isinstance(item, dict) and item.get("role") == "user":
                    user_index = index
                    break
            if user_index < 0:
                raise AgentRuntimeError(
                    "当前会话没有可重试的用户回合",
                    code="agent_retry_not_allowed",
                    status_code=409,
                )
            user_message = messages[user_index]
            turn_id = _text(user_message.get("turn_id"))
            content = _text(user_message.get("content"))
            if not turn_id or not content:
                raise AgentRuntimeError(
                    "最后用户回合缺少可恢复的上下文",
                    code="agent_retry_context_missing",
                    status_code=409,
                )
            has_answer = any(
                isinstance(item, dict)
                and item.get("role") == "assistant"
                and _text(item.get("turn_id")) == turn_id
                for item in messages
            )
            if has_answer:
                raise AgentRuntimeError(
                    "最后用户回合已有回答，不能重复生成",
                    code="agent_retry_not_allowed",
                    status_code=409,
                )
            snapshot = user_message.get("context_snapshot")
            if not isinstance(snapshot, dict):
                raise AgentRuntimeError(
                    "最后用户回合缺少上下文快照",
                    code="agent_retry_context_missing",
                    status_code=409,
                )
            model_user = self._load_retry_context(session, snapshot)
            model_messages = session.setdefault("model_messages", [])
            if not isinstance(model_messages, list):
                model_messages = []
                session["model_messages"] = model_messages
            model_index = self._model_user_index(
                model_messages,
                user_message.get("model_message_index"),
            )
            if model_index < 0:
                raise AgentRuntimeError(
                    "最后用户回合缺少模型消息记录",
                    code="agent_retry_context_missing",
                    status_code=409,
                )
            model_messages[:] = model_messages[:model_index + 1]
            model_messages[model_index] = {
                "role": "user",
                "content": model_user,
            }
            user_message["model_message_index"] = model_index

            attempt_id, attempt_count = self._begin_attempt(session)
            user_message["attempt_id"] = attempt_id
            user_message["attempt_count"] = attempt_count
            session["active_turn_id"] = turn_id
            session["status"] = "running"
            session["error"] = ""
            session["error_code"] = ""
            session["retryable"] = False
            session["final_answer"] = ""
            with _CANCEL_GUARD:
                _CANCEL_REQUESTS.discard(normalized)
            self._append_event(
                session,
                "retry_requested",
                "用户请求重试最后失败回合",
                turn_id=turn_id,
                attempt_id=attempt_id,
                attempt_count=attempt_count,
            )
            self._write_session(session)
            intent = user_message.get("intent")
            if not isinstance(intent, dict):
                intent = None
            return self._execute_pending_turn(
                session,
                normalized=normalized,
                turn_id=turn_id,
                content=content,
                intent=intent,
                run_mode=_text(snapshot.get("run_mode")),
                max_workers=snapshot.get("max_workers"),
            )

    def regenerate_last(self, session_id: str) -> dict[str, Any]:
        """Replace the latest completed answer while retaining its audit trail."""
        normalized = self._normalize_session_id(session_id)
        with _lock_for(normalized):
            session = self._read_session(normalized)
            if session.get("status") == "running":
                raise AgentRuntimeError(
                    "当前 Agent 会话正在运行，暂时不能再次回答",
                    code="agent_busy",
                    status_code=409,
                )
            if session.get("status") != "ready":
                raise AgentRuntimeError(
                    "只有已完成的回合可以再次回答",
                    code="agent_regenerate_not_allowed",
                    status_code=409,
                )
            messages = session.get("messages")
            if not isinstance(messages, list):
                messages = []
            user_index = -1
            for index in range(len(messages) - 1, -1, -1):
                item = messages[index]
                if isinstance(item, dict) and item.get("role") == "user":
                    user_index = index
                    break
            if user_index < 0:
                raise AgentRuntimeError(
                    "当前会话没有可再次回答的用户回合",
                    code="agent_regenerate_not_allowed",
                    status_code=409,
                )
            user_message = messages[user_index]
            turn_id = _text(user_message.get("turn_id"))
            content = _text(user_message.get("content"))
            if not turn_id or not content:
                raise AgentRuntimeError(
                    "最后用户回合缺少可恢复的上下文",
                    code="agent_regenerate_context_missing",
                    status_code=409,
                )
            assistant_message = next((
                item for item in reversed(messages)
                if isinstance(item, dict)
                and item.get("role") == "assistant"
                and _text(item.get("turn_id")) == turn_id
            ), None)
            if assistant_message is None:
                raise AgentRuntimeError(
                    "最后用户回合尚未生成可替换的回答",
                    code="agent_regenerate_not_allowed",
                    status_code=409,
                )
            snapshot = user_message.get("context_snapshot")
            if not isinstance(snapshot, dict):
                raise AgentRuntimeError(
                    "最后用户回合缺少上下文快照",
                    code="agent_regenerate_context_missing",
                    status_code=409,
                )
            model_user = self._load_retry_context(session, snapshot)
            model_messages = session.setdefault("model_messages", [])
            if not isinstance(model_messages, list):
                model_messages = []
                session["model_messages"] = model_messages
            model_index = self._model_user_index(
                model_messages,
                user_message.get("model_message_index"),
            )
            if model_index < 0:
                raise AgentRuntimeError(
                    "最后用户回合缺少模型消息记录",
                    code="agent_regenerate_context_missing",
                    status_code=409,
                )
            previous_attempt_id = _text(assistant_message.get("attempt_id"))
            model_messages[:] = model_messages[:model_index + 1]
            model_messages[model_index] = {
                "role": "user",
                "content": model_user,
            }
            user_message["model_message_index"] = model_index
            messages[:] = [
                item for item in messages
                if not (
                    isinstance(item, dict)
                    and item is not user_message
                    and item.get("role") == "assistant"
                    and _text(item.get("turn_id")) == turn_id
                )
            ]

            attempt_id, attempt_count = self._begin_attempt(session)
            user_message["attempt_id"] = attempt_id
            user_message["attempt_count"] = attempt_count
            session["active_turn_id"] = turn_id
            session["status"] = "running"
            session["error"] = ""
            session["error_code"] = ""
            session["retryable"] = False
            session["final_answer"] = ""
            with _CANCEL_GUARD:
                _CANCEL_REQUESTS.discard(normalized)
            self._append_event(
                session,
                "regenerate_requested",
                "用户请求重新生成最后一轮回答",
                turn_id=turn_id,
                previous_attempt_id=previous_attempt_id,
                attempt_id=attempt_id,
                attempt_count=attempt_count,
            )
            self._write_session(session)
            intent = user_message.get("intent")
            if not isinstance(intent, dict):
                intent = None
            return self._execute_pending_turn(
                session,
                normalized=normalized,
                turn_id=turn_id,
                content=content,
                intent=intent,
                run_mode=_text(snapshot.get("run_mode")),
                max_workers=snapshot.get("max_workers"),
            )

    def rename_session(
        self,
        session_id: str,
        title: str,
    ) -> dict[str, Any]:
        normalized = self._normalize_session_id(session_id)
        value = " ".join(_text(title).split())
        if not value or len(value) > 80:
            raise AgentRuntimeError(
                "会话标题长度必须为 1-80 个字符",
                code="invalid_agent_title",
                status_code=400,
            )
        with _lock_for(normalized):
            session = self._read_session(normalized)
            if session.get("status") == "running":
                raise AgentRuntimeError(
                    "当前 Agent 会话正在运行，暂时不能重命名",
                    code="agent_busy",
                    status_code=409,
                )
            previous = _text(session.get("title"))
            session["title"] = value
            self._append_event(
                session,
                "session_renamed",
                "会话已重命名",
                previous_title=previous,
                title=value,
            )
            self._write_session(session)
            return self._public_session(session)

    def run_turn(
        self,
        session_id: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        return self.send(session_id, **kwargs)

    def status(self, session_id: str = "") -> dict[str, Any]:
        resolved = _text(session_id) or self._latest_session_id()
        return self._public_session(self._read_session(resolved))

    def list_sessions(
        self,
        query: str = "",
        limit: int = 20,
    ) -> dict[str, Any]:
        count = max(1, min(int(limit or 20), 100))
        needle = _text(query).casefold()
        items: list[dict[str, Any]] = []
        if not self.session_root.is_dir():
            return {"ok": True, "sessions": []}
        try:
            candidates = [
                path for path in self.session_root.iterdir() if path.is_dir()
            ]
        except OSError:
            return {"ok": True, "sessions": []}
        for directory in candidates:
            path = directory / "session.json"
            if not path.is_file():
                continue
            try:
                session = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            if not isinstance(session, dict):
                continue
            session_id = _text(session.get("session_id")) or directory.name
            if not _SAFE_SESSION_ID.fullmatch(session_id):
                continue
            project_id = _text(session.get("project_id"))
            if project_id and project_id != self.project.id:
                continue
            messages = session.get("messages")
            if not isinstance(messages, list):
                messages = []
            user_messages = [
                item for item in messages
                if isinstance(item, dict) and item.get("role") == "user"
            ]
            assistant_messages = [
                item for item in messages
                if isinstance(item, dict) and item.get("role") == "assistant"
            ]
            last_user = _text(
                user_messages[-1].get("content") if user_messages else ""
            )
            answer = _text(
                session.get("final_answer")
                or (
                    assistant_messages[-1].get("content")
                    if assistant_messages
                    else ""
                )
            )
            first_user = _text(
                user_messages[0].get("content") if user_messages else ""
            )
            title = (
                _text(session.get("title"))
                or " ".join(first_user.split())[:80]
                or "未命名 Agent 会话"
            )
            skill = session.get("skill")
            if not isinstance(skill, dict):
                skill = {}
            skill_id = _text(skill.get("id") or session.get("skill_id"))
            skill_name = _text(skill.get("name") or skill_id)
            searchable = "\n".join([
                title,
                last_user,
                answer,
                skill_id,
                skill_name,
            ]).casefold()
            if needle and needle not in searchable:
                continue
            try:
                modified_at = path.stat().st_mtime
            except OSError:
                modified_at = 0.0
            updated_at = _text(session.get("updated_at"))
            items.append({
                "session_id": session_id,
                "title": title,
                "last_user_message": last_user[:240],
                "answer_excerpt": answer[:240],
                "skill_id": skill_id,
                "skill_name": skill_name,
                "status": _text(session.get("status")) or "ready",
                "error_code": _text(session.get("error_code")),
                "retryable": bool(session.get("retryable")),
                "turn_count": len(user_messages),
                "updated_at": updated_at,
                "_sort_timestamp": _timestamp(updated_at, modified_at),
            })
        items.sort(
            key=lambda item: (
                item["_sort_timestamp"],
                item["session_id"],
            ),
            reverse=True,
        )
        for item in items:
            item.pop("_sort_timestamp", None)
        return {"ok": True, "sessions": items[:count]}

    def delete_session(self, session_id: str) -> dict[str, Any]:
        normalized = self._normalize_session_id(session_id)
        directory = self._session_dir(normalized)
        with _lock_for(normalized):
            session = self._read_session(normalized)
            if session.get("status") == "running":
                raise AgentRuntimeError(
                    "当前 Agent 会话正在运行，暂时不能删除",
                    code="agent_busy",
                    status_code=409,
                )
            try:
                shutil.rmtree(directory)
            except FileNotFoundError as exc:
                raise AgentRuntimeError(
                    f"Agent 会话不存在: {normalized}",
                    code="agent_session_not_found",
                    status_code=404,
                ) from exc
            except OSError as exc:
                raise AgentRuntimeError(
                    "Agent 会话删除失败",
                    code="agent_session_delete_failed",
                    status_code=500,
                ) from exc
        with _CANCEL_GUARD:
            _CANCEL_REQUESTS.discard(normalized)
        return {
            "ok": True,
            "session_id": normalized,
            "deleted": True,
        }

    def sync_workflow(self, session_id: str) -> dict[str, Any]:
        normalized = self._normalize_session_id(session_id)
        with _lock_for(normalized):
            session = self._read_session(normalized)
            if session.get("status") == "running":
                raise AgentRuntimeError(
                    "当前 Agent 会话正在处理消息，暂时不能同步工作流",
                    code="agent_busy",
                    status_code=409,
                )
            workflow_id = _text(session.get("workflow_session_id"))
            if not workflow_id:
                raise AgentRuntimeError(
                    "当前 Agent 会话尚未生成工作流计划",
                    code="workflow_session_missing",
                    status_code=404,
                )
            current = self.workflow.status(workflow_id)
            merged = dict(session.get("workflow_plan") or {})
            merged.update(current)
            session["workflow_plan"] = merged
            self._append_event(
                session,
                "workflow_status_synced",
                "已同步界面操作后的工作流状态",
                workflow_session_id=workflow_id,
                status=current.get("status"),
            )
            self._write_session(session)
            return self._public_session(session)

    def audit(self, session_id: str) -> dict[str, Any]:
        return {"ok": True, **self._public_session(
            self._read_session(session_id),
            include_model=False,
        )}

    def cancel(self, session_id: str) -> dict[str, Any]:
        normalized = self._normalize_session_id(session_id)
        session = self._read_session(normalized)
        with _CANCEL_GUARD:
            _CANCEL_REQUESTS.add(normalized)
        if session.get("status") != "running":
            with _lock_for(normalized):
                current = self._read_session(normalized)
                if current.get("status") != "running":
                    current["status"] = "cancelled"
                    current["final_answer"] = current.get("final_answer") or (
                        "Agent 会话已取消。"
                    )
                    current["error"] = ""
                    current["error_code"] = "agent_cancelled"
                    current["retryable"] = True
                    self._append_event(
                        current,
                        "cancelled",
                        "用户取消了 Agent 会话",
                    )
                    self._write_session(current)
        return {
            "ok": True,
            "session_id": normalized,
            "cancellation_requested": True,
        }

    def _default_title(self, content: str) -> str:
        return " ".join(_text(content).split())[:80] or "未命名 Agent 会话"

    def _begin_attempt(
        self,
        session: dict[str, Any],
    ) -> tuple[str, int]:
        try:
            previous = max(0, int(session.get("attempt_count") or 0))
        except (TypeError, ValueError):
            previous = 0
        attempt_count = previous + 1
        attempt_id = f"att-{uuid4().hex[:12]}"
        session["attempt_count"] = attempt_count
        session["active_attempt_id"] = attempt_id
        session["active_attempt_count"] = attempt_count
        return attempt_id, attempt_count

    def _clear_active_attempt(self, session: dict[str, Any]) -> None:
        session["active_attempt_id"] = ""
        session["active_attempt_count"] = 0

    def _load_retry_context(
        self,
        session: dict[str, Any],
        snapshot: dict[str, Any],
    ) -> str:
        snapshot_id = _text(snapshot.get("snapshot_id"))
        if not snapshot_id:
            raise AgentRuntimeError(
                "最后用户回合缺少上下文快照编号",
                code="agent_retry_context_missing",
                status_code=409,
            )
        path = self._snapshot_path(session["session_id"], snapshot_id)
        if not path.is_file():
            raise AgentRuntimeError(
                "最后用户回合的上下文快照不存在",
                code="agent_retry_context_missing",
                status_code=409,
            )
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise AgentRuntimeError(
                "最后用户回合的上下文快照无法读取",
                code="agent_retry_context_missing",
                status_code=409,
            ) from exc
        if not isinstance(payload, dict):
            raise AgentRuntimeError(
                "最后用户回合的上下文快照格式无效",
                code="agent_retry_context_missing",
                status_code=409,
            )
        model_user = _text(payload.get("context_text"))
        if not model_user:
            raise AgentRuntimeError(
                "最后用户回合的上下文快照为空",
                code="agent_retry_context_missing",
                status_code=409,
            )
        return model_user

    def _model_user_index(
        self,
        model_messages: list[Any],
        preferred: Any,
    ) -> int:
        try:
            index = int(preferred)
        except (TypeError, ValueError):
            index = -1
        if (
            0 <= index < len(model_messages)
            and isinstance(model_messages[index], dict)
            and model_messages[index].get("role") == "user"
        ):
            return index
        for position in range(len(model_messages) - 1, -1, -1):
            item = model_messages[position]
            if isinstance(item, dict) and item.get("role") == "user":
                return position
        return -1

    def _execute_pending_turn(
        self,
        session: dict[str, Any],
        *,
        normalized: str,
        turn_id: str,
        content: str,
        intent: dict[str, Any] | None,
        run_mode: str,
        max_workers: Any,
    ) -> dict[str, Any]:
        try:
            if self.provider is None:
                answer = self._run_fallback(
                    session,
                    content=content,
                    intent=intent,
                    run_mode=run_mode,
                    max_workers=max_workers,
                )
            else:
                answer = self._run_model(session)
        except ProviderError as exc:
            self._mark_turn_failed(
                session,
                error="模型调用失败",
                code=_text(exc.code) or "provider_request_failed",
                event_type="provider_error",
                event_message="模型调用失败，未降级到规则模式",
            )
            raise
        except AgentRuntimeError as exc:
            self._mark_turn_failed(
                session,
                error=str(exc),
                code=_text(exc.code) or "agent_error",
                event_type="agent_error",
                event_message=str(exc),
            )
            raise
        except Exception as exc:
            self._mark_turn_failed(
                session,
                error=str(exc),
                code="agent_runtime_failed",
                event_type="agent_error",
                event_message=f"{type(exc).__name__}: {exc}",
            )
            raise

        if self._cancel_requested(normalized):
            session["status"] = "cancelled"
            session["final_answer"] = "本次 Agent 回合已取消。"
            session["error"] = ""
            session["error_code"] = "agent_cancelled"
            session["retryable"] = True
            session["active_turn_id"] = ""
            self._append_event(
                session,
                "cancelled",
                "用户取消了当前 Agent 回合",
            )
            self._clear_active_attempt(session)
            self._write_session(session)
            return self._public_session(session)

        attempt_id = _text(session.get("active_attempt_id"))
        try:
            attempt_count = int(session.get("active_attempt_count") or 0)
        except (TypeError, ValueError):
            attempt_count = 0
        session["status"] = "ready"
        session["final_answer"] = answer
        session["error"] = ""
        session["error_code"] = ""
        session["retryable"] = False
        session["active_turn_id"] = ""
        session.setdefault("messages", []).append({
            "role": "assistant",
            "content": answer,
            "at": _utc_now(),
            "turn_id": turn_id,
            "attempt_id": attempt_id,
            "attempt_count": attempt_count,
        })
        session.setdefault("model_messages", []).append({
            "role": "assistant",
            "content": answer,
        })
        self._append_event(
            session,
            "assistant_message",
            answer[:240],
            attempt_id=attempt_id,
            attempt_count=attempt_count,
        )
        self._clear_active_attempt(session)
        self._write_session(session)
        return self._public_session(session)

    def _mark_turn_failed(
        self,
        session: dict[str, Any],
        *,
        error: str,
        code: str,
        event_type: str,
        event_message: str,
    ) -> None:
        attempt_id = _text(session.get("active_attempt_id"))
        try:
            attempt_count = int(session.get("active_attempt_count") or 0)
        except (TypeError, ValueError):
            attempt_count = 0
        session["status"] = "failed"
        session["error"] = error
        session["error_code"] = code
        session["retryable"] = True
        session["active_turn_id"] = ""
        self._append_event(
            session,
            event_type,
            event_message,
            code=code,
            attempt_id=attempt_id,
            attempt_count=attempt_count,
        )
        self._clear_active_attempt(session)
        self._write_session(session)

    def _resolve_user_references(
        self,
        message: str,
        explicit: Any = None,
    ) -> list[dict[str, Any]]:
        resolved: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add(item: dict[str, Any]) -> None:
            path = _text(item.get("path"))
            if path and path not in seen:
                seen.add(path)
                resolved.append(item)

        for item in parse_references(message, self.root):
            add(item)
        if explicit is None:
            return resolved
        if not isinstance(explicit, list):
            raise AgentRuntimeError(
                "references 必须是数组",
                code="invalid_agent_references",
            )
        for raw in explicit:
            value = ""
            if isinstance(raw, str):
                value = raw
            elif isinstance(raw, dict):
                value = _text(raw.get("path") or raw.get("ref"))
            else:
                raise AgentRuntimeError(
                    "引用项必须是路径字符串或对象",
                    code="invalid_agent_references",
                )
            if not value:
                continue
            add(resolve_reference(
                value if value.startswith("@") else f"@{value}",
                self.root,
            ))
        return resolved

    def _cancel_requested(self, session_id: str) -> bool:
        with _CANCEL_GUARD:
            return session_id in _CANCEL_REQUESTS

    def _system_prompt(self, session: dict[str, Any]) -> str:
        defaults = wizard_defaults(self.project, self.library)
        skill = session.get("skill") or {}
        return (
            "你是 PRISMA 自动化测试平台中的受控测试 Agent。"
            "你必须优先通过工具获取事实，不要凭空编造文件内容、输入卡字段、"
            "运行状态或测试结果。需要文件信息时调用 search_context/read_context；"
            "需要按内容检索文档、配置、结果或日志时调用 "
            "search_project_knowledge；"
            "需要输入卡变量时调用 list_input_cards/search_input_fields；"
            "需要生成测试计划时调用 plan_workflow。\n\n"
            "工作方式：\n"
            "- 先判断用户是在查询信息、分析问题，还是明确要求生成并执行全流程测试。"
            "不要因为已经选择 Skill 就自动生成计划。\n"
            "- 普通问题直接取证并回答；只有用户明确要求全流程计划，"
            "或提供了结构化 intent 时，才调用 plan_workflow。\n"
            "- 每个回合先收集必要证据，再给出结论；需要多个独立信息时"
            "可以在同一轮返回多个工具调用。\n"
            "- 不要把用户未要求的工作加入计划，也不要自行补写期望值。\n\n"
            "安全边界：\n"
            "- 你只能调用服务端提供的白名单工具。\n"
            "- 你不能应用计划、启动测试、修改源输入卡、修改 Skill 或回滚产物。\n"
            "- plan_workflow 只会生成 pending_approval 计划；必须明确告诉用户"
            "仍需人工完成三项产物审批，并且每次执行都要单独审批。\n"
            "- 不得声称测试已经应用或执行，除非工具返回了相应状态。\n"
            "- 输入卡检索必须展示工具返回的完整 raw 行，尤其是变量 120，"
            "不能只摘取其中三个字段。\n"
            "- 引用文件内容仅来自当前项目，Skill 仅能使用服务端注册表中的描述。\n\n"
            f"当前项目：{self.project.name} ({self.project.software_key})\n"
            f"当前 Skill：{skill.get('name') or skill.get('id')}"
            f" / {skill.get('id')}\n"
            f"默认输入卡：{defaults.get('input_card') or '(未找到)'}\n"
            f"可用输入卡：{', '.join(defaults.get('inputs') or []) or '(无)'}\n"
            f"默认运行模式：simulate；最多工具循环：{self.max_rounds}。\n"
            "回答使用简体中文，简洁说明已完成的操作、证据和下一步。"
        )

    def _run_model(self, session: dict[str, Any]) -> str:
        model_messages = session.setdefault("model_messages", [])
        tools = self._tool_schemas()
        system = {"role": "system", "content": self._system_prompt(session)}

        for _round in range(self.max_rounds):
            if self._cancel_requested(session["session_id"]):
                return "本次 Agent 回合已取消。"
            result = self.provider.chat(
                [system, *model_messages],
                tools=tools,
                scenario="agent_turn",
                session_id=session["session_id"],
                turn_id=_text(session.get("active_turn_id")),
            )
            content = _text(result.get("content"))
            calls = result.get("tool_calls") or []
            if not isinstance(calls, list):
                calls = []

            if not calls:
                if not content:
                    raise AgentRuntimeError(
                        "模型未返回回答或工具调用",
                        code="empty_agent_response",
                        status_code=502,
                    )
                return content

            openai_calls = []
            for call in calls:
                if not isinstance(call, dict):
                    continue
                name = _text(call.get("name"))
                if not name:
                    continue
                call_id = _text(call.get("id")) or f"call-{uuid4().hex[:12]}"
                arguments = _safe_arguments(call.get("arguments"))
                arguments_json = _text(call.get("arguments_json"))
                if not arguments_json:
                    arguments_json = json.dumps(
                        arguments,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                openai_calls.append({
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": arguments_json,
                    },
                })
                self._append_event(
                    session,
                    "tool_call",
                    self._tool_label(name),
                    tool_call_id=call_id,
                    name=name,
                    arguments=arguments,
                    attempt_id=_text(session.get("active_attempt_id")),
                    attempt_count=session.get("active_attempt_count") or 0,
                )
                observation = self._execute_tool(
                    session,
                    call_id=call_id,
                    name=name,
                    arguments=arguments,
                    arguments_error=_text(call.get("arguments_error")),
                )
                observation_text = _bounded_json_text(observation)
                model_messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": name,
                    "content": observation_text,
                })
                self._record_tool_result(
                    session,
                    call_id=call_id,
                    name=name,
                    arguments=arguments,
                    observation=observation,
                    observation_text=observation_text,
                )

            if not openai_calls:
                raise AgentRuntimeError(
                    "模型返回了无效工具调用",
                    code="invalid_tool_call",
                    status_code=502,
                )
            model_messages.insert(
                len(model_messages) - len(openai_calls),
                {
                    "role": "assistant",
                    "content": content or None,
                    "tool_calls": openai_calls,
                },
            )
            self._write_session(session)

        message = (
            f"已达到单回合最多 {self.max_rounds} 轮工具调用限制。"
            "请缩小任务范围后继续。"
        )
        self._append_event(
            session,
            "max_rounds",
            message,
        )
        raise AgentRuntimeError(
            message,
            code="agent_max_rounds",
            status_code=409,
        )

    def _record_tool_result(
        self,
        session: dict[str, Any],
        *,
        call_id: str,
        name: str,
        arguments: dict[str, Any],
        observation: dict[str, Any],
        observation_text: str,
    ) -> None:
        ok = observation.get("ok") is not False
        summary = (
            _text(observation.get("error"))
            or _text(observation.get("message"))
            or ("工具调用完成" if ok else "工具调用失败")
        )
        preview = observation_text[:8000]
        attempt_id = _text(session.get("active_attempt_id"))
        try:
            attempt_count = int(session.get("active_attempt_count") or 0)
        except (TypeError, ValueError):
            attempt_count = 0
        session.setdefault("tool_calls", []).append({
            "id": call_id,
            "name": name,
            "ok": ok,
            "arguments": arguments,
            "summary": summary,
            "result_preview": preview,
            "at": _utc_now(),
            "turn_id": _text(session.get("active_turn_id")),
            "attempt_id": attempt_id,
            "attempt_count": attempt_count,
        })
        self._append_event(
            session,
            "tool_result",
            summary,
            tool_call_id=call_id,
            name=name,
            ok=ok,
            result_preview=preview,
            attempt_id=attempt_id,
            attempt_count=attempt_count,
        )
        self._write_session(session)

    def _tool_label(self, name: str) -> str:
        return {
            "search_context": "搜索项目上下文",
            "search_project_knowledge": "检索项目知识片段",
            "read_context": "读取文件或文档",
            "list_skills": "读取 Skill 白名单",
            "list_input_cards": "列出输入卡",
            "search_input_fields": "检索输入卡变量",
            "plan_workflow": "生成受控测试计划",
            "get_workflow_status": "读取工作流状态",
            "get_workflow_audit": "读取工作流审计",
        }.get(name, f"调用工具 {name}")

    def _execute_tool(
        self,
        session: dict[str, Any],
        *,
        call_id: str,
        name: str,
        arguments: dict[str, Any],
        arguments_error: str = "",
    ) -> dict[str, Any]:
        allowed = {
            item["function"]["name"]
            for item in self._tool_schemas()
        }
        if name not in allowed:
            return _tool_failure(
                "tool_not_allowed",
                f"工具不在白名单中: {name}",
            )
        if arguments_error:
            return _tool_failure(
                "invalid_tool_arguments",
                arguments_error,
            )
        try:
            if name == "search_context":
                return self._tool_search_context(arguments)
            if name == "search_project_knowledge":
                return self._tool_search_project_knowledge(arguments)
            if name == "read_context":
                return self._tool_read_context(arguments)
            if name == "list_skills":
                return self._tool_list_skills()
            if name == "list_input_cards":
                return self._tool_list_input_cards()
            if name == "search_input_fields":
                return self._tool_search_input_fields(arguments)
            if name == "plan_workflow":
                return self._tool_plan_workflow(
                    session,
                    call_id=call_id,
                    arguments=arguments,
                )
            if name == "get_workflow_status":
                return self._tool_get_workflow_status(session, arguments)
            if name == "get_workflow_audit":
                return self._tool_get_workflow_audit(session, arguments)
        except (AIAgentError, ContextReferenceError, ValueError, OSError) as exc:
            return _tool_failure(
                getattr(exc, "code", "tool_execution_failed"),
                str(exc),
            )
        except Exception as exc:
            return _tool_failure(
                "tool_execution_failed",
                f"{type(exc).__name__}: {exc}",
            )
        return _tool_failure(
            "tool_not_allowed",
            f"工具不在白名单中: {name}",
        )

    def _tool_search_context(self, arguments: dict[str, Any]) -> dict[str, Any]:
        query = _text(arguments.get("query"))
        limit = self._int_argument(arguments, "limit", 30, 1, 100)
        return {
            "ok": True,
            "references": search_references(
                self.root,
                query,
                limit=limit,
            ),
        }

    def _tool_search_project_knowledge(
        self,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        query = _text(arguments.get("query"))
        if not query:
            raise AgentRuntimeError(
                "search_project_knowledge 缺少 query",
                code="invalid_tool_arguments",
            )
        category = _text(arguments.get("category"))
        limit = self._int_argument(arguments, "limit", 8, 1, 30)
        return search_project_knowledge(
            self.root,
            query,
            category=category,
            limit=limit,
        )

    def _tool_read_context(self, arguments: dict[str, Any]) -> dict[str, Any]:
        ref = _text(arguments.get("ref"))
        if not ref:
            raise AgentRuntimeError(
                "read_context 缺少 ref",
                code="invalid_tool_arguments",
            )
        return resolve_reference(
            ref if ref.startswith("@") else f"@{ref}",
            self.root,
        )

    def _tool_list_skills(self) -> dict[str, Any]:
        skills = [skill.to_dict() for skill in available_skills(self.project)]
        return {
            "ok": True,
            "default_skill_id": default_skill_id(self.project),
            "skills": skills,
        }

    def _tool_list_input_cards(self) -> dict[str, Any]:
        defaults = wizard_defaults(self.project, self.library)
        return {
            "ok": True,
            "default_input_card": defaults.get("input_card") or "",
            "inputs": defaults.get("inputs") or [],
        }

    def _tool_search_input_fields(
        self,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        query = _text(arguments.get("query"))
        if not query:
            raise AgentRuntimeError(
                "search_input_fields 缺少 query",
                code="invalid_tool_arguments",
            )
        card = _text(arguments.get("card"))
        if not card:
            card = _text(
                wizard_defaults(self.project, self.library).get("input_card")
            )
        if not card:
            raise AgentRuntimeError(
                "当前项目没有默认输入卡",
                code="input_not_found",
            )
        path = self._resolve_input_card(card)
        limit = self._int_argument(arguments, "limit", 50, 1, 200)
        search_all = arguments.get("all", True) is not False
        result = search_input_file(
            path,
            query,
            limit=limit,
            search_all=search_all,
            display_path=self._relative_input(card),
        )
        if result.get("ok") is not True:
            return result
        return result

    def _tool_plan_workflow(
        self,
        session: dict[str, Any],
        *,
        call_id: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        intent = arguments.get("intent")
        if intent is not None and not isinstance(intent, dict):
            raise AgentRuntimeError(
                "plan_workflow.intent 必须是对象",
                code="invalid_tool_arguments",
            )
        skill_id = _text(arguments.get("skill_id")) or _text(
            session.get("skill_id")
        )
        plan = self.workflow.plan(
            skill_id=skill_id,
            intent=intent,
            instruction=_text(arguments.get("instruction")),
            run_mode=_text(arguments.get("run_mode")),
            max_workers=arguments.get("max_workers"),
        )
        session["workflow_session_id"] = plan["session_id"]
        session["workflow_plan"] = plan
        self._append_event(
            session,
            "workflow_planned",
            "已生成待审批测试计划",
            workflow_session_id=plan["session_id"],
            tool_call_id=call_id,
            status=plan.get("status"),
        )
        return plan

    def _tool_get_workflow_status(
        self,
        session: dict[str, Any],
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        workflow_id = self._workflow_id(session, arguments)
        current = self.workflow.status(workflow_id)
        if workflow_id == _text(session.get("workflow_session_id")):
            merged = dict(session.get("workflow_plan") or {})
            merged.update(current)
            session["workflow_plan"] = merged
            self._append_event(
                session,
                "workflow_status_refreshed",
                "已同步工作流最新状态",
                workflow_session_id=workflow_id,
                status=current.get("status"),
            )
        return current

    def _tool_get_workflow_audit(
        self,
        session: dict[str, Any],
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        workflow_id = self._workflow_id(session, arguments)
        return self.workflow.audit(workflow_id)

    def _workflow_id(
        self,
        session: dict[str, Any],
        arguments: dict[str, Any],
    ) -> str:
        workflow_id = _text(arguments.get("session_id")) or _text(
            session.get("workflow_session_id")
        )
        if not workflow_id:
            raise AgentRuntimeError(
                "当前 Agent 会话尚未生成工作流计划",
                code="workflow_session_missing",
                status_code=404,
            )
        return workflow_id

    def _resolve_input_card(self, value: Any) -> Path:
        card = self._relative_input(_text(value))
        inputs_root = (self.root / "inputs").resolve()
        path = (inputs_root / card).resolve()
        try:
            path.relative_to(inputs_root)
        except ValueError as exc:
            raise AgentRuntimeError(
                "输入卡路径越界",
                code="invalid_input_card",
            ) from exc
        if not path.is_file():
            raise AgentRuntimeError(
                f"输入卡不存在: inputs/{card}",
                code="input_not_found",
            )
        return path

    def _relative_input(self, value: str) -> str:
        card = _text(value).replace("\\", "/")
        if card.lower().startswith("inputs/"):
            card = card[7:]
        path = Path(card)
        if not card or path.is_absolute() or ".." in path.parts:
            raise AgentRuntimeError(
                "输入卡必须是当前项目 inputs 目录内的相对路径",
                code="invalid_input_card",
            )
        return path.as_posix()

    def _int_argument(
        self,
        arguments: dict[str, Any],
        name: str,
        default: int,
        minimum: int,
        maximum: int,
    ) -> int:
        raw = arguments.get(name)
        if raw in (None, ""):
            return default
        try:
            value = int(raw)
        except (TypeError, ValueError) as exc:
            raise AgentRuntimeError(
                f"{name} 必须是整数",
                code="invalid_tool_arguments",
            ) from exc
        return max(minimum, min(value, maximum))

    def _run_fallback(
        self,
        session: dict[str, Any],
        *,
        content: str,
        intent: dict[str, Any] | None,
        run_mode: str,
        max_workers: Any,
    ) -> str:
        query = self._fallback_field_query(content)
        if query:
            observation = self._tool_search_input_fields({"query": query})
            call_id = f"fallback-{uuid4().hex[:12]}"
            self._record_tool_result(
                session,
                call_id=call_id,
                name="search_input_fields",
                arguments={"query": query},
                observation=observation,
                observation_text=_bounded_json_text(observation),
            )
            results = observation.get("results") or []
            if results:
                first = results[0]
                fields = " | ".join(
                    str(item) for item in first.get("fields") or []
                )
                raw_line = first.get("raw") or " ".join(
                    str(item) for item in first.get("fields") or []
                )
                return (
                    f"在 `{observation.get('path') or '-'}` 中找到变量 "
                    f"`{query}`，完整记录如下：\n\n"
                    f"```\n{raw_line}\n```\n\n"
                    f"- 行号：{first.get('line_no') or '-'}\n"
                    f"- 字段：{fields or '-'}"
                )

        should_plan = bool(intent) or self._fallback_plan_requested(content)
        if should_plan and session.get("skill_id"):
            plan_intent = dict(intent or {})
            observation = self._tool_plan_workflow(
                session,
                call_id=f"fallback-{uuid4().hex[:12]}",
                arguments={
                    "skill_id": session["skill_id"],
                    "intent": plan_intent,
                    "instruction": content,
                    "run_mode": run_mode,
                    "max_workers": max_workers,
                },
            )
            call_id = f"fallback-{uuid4().hex[:12]}"
            self._record_tool_result(
                session,
                call_id=call_id,
                name="plan_workflow",
                arguments={"intent": plan_intent},
                observation=observation,
                observation_text=_bounded_json_text(observation),
            )
            return (
                "已生成待审批测试计划。\n\n"
                f"- 工作流：`{observation.get('session_id')}`\n"
                f"- 状态：`{observation.get('status')}`\n"
                f"- 用例数：{((observation.get('summary') or {}).get('case_count') or 0)}\n\n"
                "仍需人工分别审批剧本、结果表和配置快照；应用后每次执行还需单独审批。"
            )

        skills = available_skills(self.project)
        names = "、".join(skill.name for skill in skills) or "(无)"
        return (
            "当前尚未配置可用的大模型连接，已使用本地规则模式。\n\n"
            f"可调用 Skill：{names}\n\n"
            "你可以直接输入具体变量（例如 `120`）检索完整输入卡行，"
            "或明确要求“生成全流程测试计划”。配置模型连接后可启用多轮自主工具调用。"
        )

    def _fallback_plan_requested(self, content: str) -> bool:
        return bool(
            re.search(
                r"(?:生成|创建|编排|制定|规划|接管|执行|跑完|完成)"
                r".{0,16}(?:全流程|端到端|测试计划|测试用例|用例编排)"
                r"|(?:全流程|端到端).{0,12}(?:测试|执行|计划)",
                content,
                re.IGNORECASE,
            )
        )

    def _fallback_field_query(self, content: str) -> str:
        match = re.search(
            r"(?:变量|字段|参数|变量定位)\s*[:：]?\s*"
            r"([A-Za-z0-9][A-Za-z0-9:._@-]{0,79})",
            content,
        )
        if match:
            return match.group(1)
        stripped = re.sub(r"@skill:[a-z0-9_-]+", "", content).strip()
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:._@-]{0,79}", stripped):
            return stripped
        return ""

    def _public_session(
        self,
        session: dict[str, Any],
        *,
        include_model: bool = False,
    ) -> dict[str, Any]:
        payload = json.loads(json.dumps(session, ensure_ascii=False))
        if not include_model:
            payload.pop("model_messages", None)
        payload.pop("active_turn_id", None)
        payload.pop("active_attempt_id", None)
        payload.pop("active_attempt_count", None)
        return {
            "ok": True,
            **payload,
            "workflow": session.get("workflow_plan"),
        }

    def _tool_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "search_context",
                    "description": "按文件名或路径片段搜索当前项目内可引用文件。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "limit": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 100,
                            },
                        },
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "search_project_knowledge",
                    "description": (
                        "检索当前项目文本、DOCX 或 XLSX 的内容片段，"
                        "返回带路径、起止行号、哈希和摘录的证据。"
                        "回答必须引用这些证据，不得编造未返回的内容。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "category": {
                                "type": "string",
                                "enum": [
                                    item["id"]
                                    for item in context_categories()
                                ],
                            },
                            "limit": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 30,
                            },
                        },
                        "required": ["query"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_context",
                    "description": "读取当前项目内一个文本、DOCX 或 XLSX 文件的内容预览。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "ref": {"type": "string"},
                        },
                        "required": ["ref"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "list_skills",
                    "description": "读取当前软件可用的 Skill 白名单描述。",
                    "parameters": {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "list_input_cards",
                    "description": "列出当前项目 inputs 目录中的输入卡。",
                    "parameters": {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "search_input_fields",
                    "description": (
                        "检索输入卡变量或字段，返回匹配记录。每条结果包含完整 "
                        "raw 行、fields 和 line_fields，必须优先展示 raw。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "card": {
                                "type": "string",
                                "description": "inputs 目录内的相对路径；省略时使用默认输入卡。",
                            },
                            "query": {"type": "string"},
                            "limit": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 200,
                            },
                            "all": {"type": "boolean"},
                        },
                        "required": ["query"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "plan_workflow",
                    "description": (
                        "生成全流程测试计划。只生成 pending_approval 计划，"
                        "不会应用产物、执行测试或修改源输入卡。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "skill_id": {"type": "string"},
                            "instruction": {"type": "string"},
                            "run_mode": {
                                "type": "string",
                                "enum": ["simulate", "real"],
                            },
                            "max_workers": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 64,
                            },
                            "intent": {
                                "type": "object",
                                "properties": {
                                    "input_card": {"type": "string"},
                                    "count": {
                                        "type": "integer",
                                        "minimum": 1,
                                    },
                                    "start": {
                                        "type": "integer",
                                        "minimum": 1,
                                    },
                                    "prefix": {"type": "string"},
                                    "run_dir_template": {"type": "string"},
                                    "timeout": {"type": "integer"},
                                    "variables": {
                                        "type": "array",
                                        "items": {"type": "object"},
                                    },
                                    "checks": {
                                        "type": "array",
                                        "items": {"type": "object"},
                                    },
                                },
                                "additionalProperties": True,
                            },
                        },
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_workflow_status",
                    "description": "读取当前 Agent 最近工作流或指定工作流的只读状态。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "session_id": {"type": "string"},
                        },
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_workflow_audit",
                    "description": "读取当前 Agent 最近工作流或指定工作流的只读审计。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "session_id": {"type": "string"},
                        },
                        "additionalProperties": False,
                    },
                },
            },
        ]
