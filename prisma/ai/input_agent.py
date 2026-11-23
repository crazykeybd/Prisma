"""Controlled planning, preview, apply, audit, and rollback for input decks."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any

from ai.audit import AuditStore, utc_now
from ai.config import AIConfig, load_ai_config
from ai.provider import (
    InstructionError,
    OpenAICompatibleProvider,
    ProviderError,
    parse_edit_requests,
)
from common.input_deck_parser import modify_input_fields, search_input_file


_AI_WRITE_LOCK = threading.RLock()


class AIAgentError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "ai_error",
        details: dict | None = None,
        status_code: int = 400,
    ):
        super().__init__(message)
        self.code = code
        self.details = details or {}
        self.status_code = status_code

    def to_dict(self) -> dict:
        return {
            "ok": False,
            "error": str(self),
            "code": self.code,
            **self.details,
        }


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.prisma-ai-", dir=str(path.parent)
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


def _display_path(project, path: Path) -> str:
    project_root = Path(project.root).resolve()
    try:
        return path.resolve().relative_to(project_root).as_posix()
    except ValueError:
        return str(path)


def _candidate_preview(items: list[dict], limit: int = 12) -> list[dict]:
    return [
        {
            "target": item.get("target"),
            "line_no": item.get("line_no"),
            "field": item.get("field"),
            "value": item.get("value"),
            "description": item.get("description"),
            "record_id": item.get("record_id"),
            "keyword": item.get("keyword"),
        }
        for item in items[:limit]
    ]


def _edit_pairs(edits: list[dict]) -> list[tuple[str, str]]:
    return [
        (str(item["target"]), str(item["new_value"]))
        for item in edits
    ]


class InputEditAgent:
    def __init__(self, project, config: AIConfig | None = None):
        self.project = project
        self.config = config or load_ai_config()
        self.audit = AuditStore(project.root)

    def capabilities(self) -> dict:
        return {
            "ok": True,
            "stage": "input-edit-mvp",
            "features": {
                "input_edit_plan": True,
                "input_edit_preview": True,
                "input_edit_apply": True,
                "input_edit_rollback": True,
                "audit_trail": True,
                "script_generation": False,
                "byok_runtime": True,
                "provider_connection_test": True,
            },
            "gateway": self.config.public_dict(),
            "safety": {
                "requires_approval": True,
                "dry_run_before_apply": True,
                "snapshot_before_apply": True,
                "model_can_only_choose_candidates": True,
                "allowed_input_root": "inputs",
            },
        }

    def _validate_path(self, path: str | Path) -> Path:
        candidate = Path(path).resolve()
        project_root = Path(self.project.root).resolve()
        inputs_root = (project_root / "inputs").resolve()
        try:
            candidate.relative_to(inputs_root)
        except ValueError as exc:
            raise AIAgentError(
                "AI 只能修改当前项目 inputs 目录中的输入卡",
                code="input_path_required",
            ) from exc
        if not candidate.is_file():
            raise AIAgentError(f"输入卡不存在: {candidate}", code="input_not_found")
        size = candidate.stat().st_size
        if size > self.config.max_file_bytes:
            raise AIAgentError(
                f"输入卡超过 AI 处理上限: {size} > {self.config.max_file_bytes} 字节",
                code="input_too_large",
            )
        return candidate

    def _search(self, query: str, limit: int = 1000) -> list[dict]:
        result = search_input_file(
            self.path,
            query,
            limit=limit,
            search_all=True,
            display_path=_display_path(self.project, self.path),
        )
        if not result.get("ok"):
            raise AIAgentError(
                str(result.get("error") or "输入卡检索失败"),
                code="input_search_failed",
            )
        return list(result.get("results") or [])

    def _candidates_for_request(self, request) -> list[dict]:
        if request.target:
            candidates = self._search(request.target)
        else:
            candidates = self._search(request.query)
            if not candidates and " " in request.query:
                for term in request.query.split():
                    candidates = self._search(term, limit=200)
                    if candidates:
                        break
        if not candidates:
            raise AIAgentError(
                f"没有找到与“{request.query or request.target}”匹配的输入卡字段",
                code="no_candidate",
                details={"query": request.query, "target": request.target},
            )
        return candidates

    def _select_rule_candidate(self, request) -> dict:
        candidates = self._candidates_for_request(request)
        if request.target:
            exact = [
                item for item in candidates
                if str(item.get("target")) == request.target
            ]
            if len(exact) == 1:
                return exact[0]
        if request.ordinal is not None:
            if request.ordinal < 1 or request.ordinal > len(candidates):
                raise AIAgentError(
                    f"字段序号越界: 第 {request.ordinal} 个，共匹配 {len(candidates)} 个",
                    code="ordinal_out_of_range",
                )
            return candidates[request.ordinal - 1]
        if len(candidates) == 1:
            return candidates[0]
        raise AIAgentError(
            f"“{request.query or request.target}”匹配到多个字段，请补充行号或第几个值",
            code="ambiguous_candidate",
            details={"candidates": _candidate_preview(candidates)},
        )

    def _direct_edits(self, edits: list[dict]) -> list[dict]:
        if not isinstance(edits, list) or not edits:
            raise AIAgentError("edits 必须是非空数组", code="invalid_edits")
        if len(edits) > self.config.max_edits:
            raise AIAgentError(
                f"单次最多修改 {self.config.max_edits} 个字段",
                code="too_many_edits",
            )
        planned: list[dict] = []
        seen: set[str] = set()
        for index, item in enumerate(edits, 1):
            if not isinstance(item, dict):
                raise AIAgentError(
                    f"第 {index} 个修改项必须是对象", code="invalid_edits"
                )
            target = str(item.get("target") or "").strip()
            value = str(item.get("new_value") or "").strip()
            if not target or not value:
                raise AIAgentError(
                    f"第 {index} 个修改项缺少 target 或 new_value",
                    code="invalid_edits",
                )
            if target in seen:
                raise AIAgentError(
                    f"变量定位重复: {target}", code="duplicate_target"
                )
            seen.add(target)
            candidates = self._search(target)
            match = next(
                (entry for entry in candidates if entry.get("target") == target),
                None,
            )
            if match is None:
                raise AIAgentError(
                    f"输入卡中不存在变量定位: {target}",
                    code="target_not_found",
                )
            planned.append({
                "target": target,
                "new_value": value,
                "current_value": str(match.get("value") or ""),
                "line_no": match.get("line_no"),
                "field": match.get("field"),
                "description": match.get("description") or "",
                "record_id": match.get("record_id") or "",
                "keyword": match.get("keyword") or "",
                "reason": str(item.get("reason") or "用户指定字段修改"),
            })
        return planned

    def _rule_plan(self, instruction: str) -> list[dict]:
        try:
            requests = parse_edit_requests(instruction)
        except InstructionError as exc:
            raise AIAgentError(str(exc), code="instruction_not_understood") from exc
        if len(requests) > self.config.max_edits:
            raise AIAgentError(
                f"单次最多修改 {self.config.max_edits} 个字段",
                code="too_many_edits",
            )
        planned: list[dict] = []
        seen: set[str] = set()
        for request in requests:
            candidate = self._select_rule_candidate(request)
            target = str(candidate.get("target") or "")
            if target in seen:
                raise AIAgentError(
                    f"变量定位重复: {target}", code="duplicate_target"
                )
            seen.add(target)
            planned.append({
                "target": target,
                "new_value": request.new_value,
                "current_value": str(candidate.get("value") or ""),
                "line_no": candidate.get("line_no"),
                "field": candidate.get("field"),
                "description": candidate.get("description") or "",
                "record_id": candidate.get("record_id") or "",
                "keyword": candidate.get("keyword") or "",
                "reason": "规则规划器根据字段描述和序号定位",
            })
        return planned

    def _model_candidates(self, instruction: str) -> tuple[list[dict], list]:
        try:
            requests = parse_edit_requests(instruction)
        except InstructionError:
            requests = []
        candidates: list[dict] = []
        seen: set[str] = set()
        for request in requests:
            try:
                found = self._candidates_for_request(request)
            except AIAgentError:
                continue
            for item in found:
                target = str(item.get("target") or "")
                if target and target not in seen:
                    seen.add(target)
                    candidates.append(item)
        if not candidates:
            candidates = self._search("", limit=1000)
        return candidates, requests

    def _model_plan(self, instruction: str) -> list[dict]:
        provider = OpenAICompatibleProvider(self.config)
        candidates, requests = self._model_candidates(instruction)
        if not candidates:
            raise AIAgentError("输入卡中没有可供模型选择的字段", code="no_candidate")
        try:
            model_edits = provider.plan(
                instruction=instruction,
                path=_display_path(self.project, self.path),
                profile=str(self.profile),
                candidates=candidates,
            )
        except ProviderError as exc:
            raise AIAgentError(
                str(exc), code="provider_error", status_code=502
            ) from exc
        if not model_edits:
            raise AIAgentError(
                "模型未能确定要修改的字段",
                code="no_candidate",
                details={"candidates": _candidate_preview(candidates)},
            )
        if len(model_edits) > self.config.max_edits:
            raise AIAgentError(
                f"模型返回的修改项超过上限 {self.config.max_edits}",
                code="too_many_edits",
            )
        by_target = {str(item.get("target")): item for item in candidates}
        planned: list[dict] = []
        seen: set[str] = set()
        for item in model_edits:
            if item.target not in by_target:
                raise AIAgentError(
                    f"模型选择了候选列表之外的变量定位: {item.target}",
                    code="invalid_model_target",
                )
            if item.target in seen:
                raise AIAgentError(
                    f"模型返回重复变量定位: {item.target}",
                    code="duplicate_target",
                )
            seen.add(item.target)
            candidate = by_target[item.target]
            planned.append({
                "target": item.target,
                "new_value": item.new_value,
                "current_value": str(candidate.get("value") or ""),
                "line_no": candidate.get("line_no"),
                "field": candidate.get("field"),
                "description": candidate.get("description") or "",
                "record_id": candidate.get("record_id") or "",
                "keyword": candidate.get("keyword") or "",
                "reason": item.reason or "模型根据字段描述定位",
            })
        if requests and len(planned) < len(requests):
            planned[0]["warning"] = (
                f"指令包含 {len(requests)} 个修改动作，模型只返回 {len(planned)} 项"
            )
        return planned

    def _dry_run(self, edits: list[dict]) -> dict:
        result = modify_input_fields(
            self.path,
            _edit_pairs(edits),
            apply=False,
            input_format=self.profile,
        )
        if not result.get("ok"):
            raise AIAgentError(
                str(result.get("error") or "输入卡预检失败"),
                code="preview_failed",
                details={"preview": result},
            )
        return result

    def _risk(self, edits: list[dict]) -> str:
        if len(edits) >= 10:
            return "high"
        if len(edits) >= 4:
            return "medium"
        return "low"

    def plan(
        self,
        path: str | Path,
        *,
        instruction: str = "",
        edits: list[dict] | None = None,
        profile: str = "",
    ) -> dict:
        self.path = self._validate_path(path)
        self.profile = str(profile or "").strip() or None
        source = "explicit" if edits else self.config.active_provider
        if edits:
            planned = self._direct_edits(edits)
        elif source == "openai_compatible":
            planned = self._model_plan(str(instruction or "").strip())
        else:
            planned = self._rule_plan(str(instruction or "").strip())
        if not planned:
            raise AIAgentError("没有生成任何修改项", code="empty_plan")
        if len(planned) > self.config.max_edits:
            raise AIAgentError(
                f"单次最多修改 {self.config.max_edits} 个字段",
                code="too_many_edits",
            )
        for item in planned:
            if item["new_value"] == item["current_value"]:
                raise AIAgentError(
                    f"新值与当前值相同: {item['target']}",
                    code="no_change",
                )

        base_bytes = self.path.read_bytes()
        base_hash = _sha256(base_bytes)
        preview = self._dry_run(planned)
        display_path = _display_path(self.project, self.path)
        provider_info = {
            "name": source,
            "model": self.config.model if source == "openai_compatible" else "",
        }
        warnings = [
            item["warning"] for item in planned if item.get("warning")
        ]
        if len(planned) >= 4:
            warnings.append(f"本次计划包含 {len(planned)} 个字段修改，请逐项核对")
        plan = {
            "edits": planned,
            "summary": {
                "edit_count": len(planned),
                "risk": self._risk(planned),
                "profile": preview.get("profile") or self.profile or "",
                "format": preview.get("format") or "",
            },
            "warnings": warnings,
            "diff": preview.get("diff") or "",
            "requires_approval": True,
        }
        session = self.audit.create(
            project_id=self.project.id,
            path=display_path,
            instruction=str(instruction or ""),
            provider=provider_info,
            base_sha256=base_hash,
            base_size=len(base_bytes),
            snapshot_bytes=base_bytes,
            snapshot_suffix=self.path.suffix,
            plan=plan,
        )
        return {
            "ok": True,
            "session_id": session["session_id"],
            "status": session["status"],
            "path": display_path,
            "provider": provider_info,
            "plan": plan,
            "created_at": session["created_at"],
        }

    def _load_session(self, session_id: str) -> dict:
        try:
            return self.audit.read(session_id)
        except FileNotFoundError as exc:
            raise AIAgentError(str(exc), code="session_not_found", status_code=404) from exc
        except ValueError as exc:
            raise AIAgentError(str(exc), code="invalid_session") from exc

    def _session_path(self, session: dict) -> Path:
        raw = str(session.get("path") or "")
        project_root = Path(self.project.root).resolve()
        inputs_root = (project_root / "inputs").resolve()
        path = (project_root / raw).resolve()
        try:
            path.relative_to(inputs_root)
        except ValueError as exc:
            raise AIAgentError("审计记录中的文件路径越界", code="invalid_session") from exc
        return path

    def _check_base(self, session: dict, path: Path) -> bytes:
        if not path.is_file():
            raise AIAgentError("计划对应的输入卡已不存在", code="input_not_found")
        data = path.read_bytes()
        if _sha256(data) != session.get("base_sha256"):
            raise AIAgentError(
                "输入卡在生成计划后已被修改，请重新生成计划",
                code="stale_plan",
                status_code=409,
            )
        return data

    def preview(self, session_id: str) -> dict:
        session = self._load_session(session_id)
        if session.get("status") != "pending_approval":
            raise AIAgentError(
                f"当前会话状态不允许预览: {session.get('status')}",
                code="invalid_status",
                status_code=409,
            )
        path = self._session_path(session)
        self._check_base(session, path)
        self.path = path
        self.profile = str(
            (session.get("plan") or {}).get("summary", {}).get("profile") or ""
        ) or None
        preview = self._dry_run((session.get("plan") or {}).get("edits") or [])
        self.audit.append_event(session_id, "previewed", "已重新执行 dry-run")
        return {
            "ok": True,
            "session_id": session_id,
            "status": "pending_approval",
            "path": session.get("path"),
            "edits": (session.get("plan") or {}).get("edits") or [],
            "diff": preview.get("diff") or "",
            "summary": (session.get("plan") or {}).get("summary") or {},
            "warnings": (session.get("plan") or {}).get("warnings") or [],
        }

    def _verify_applied(self, edits: list[dict]) -> None:
        for item in edits:
            result = search_input_file(
                self.path,
                item["target"],
                limit=10,
                search_all=True,
                display_path=_display_path(self.project, self.path),
            )
            matches = [
                entry for entry in result.get("results") or []
                if entry.get("target") == item["target"]
            ]
            if len(matches) != 1 or str(matches[0].get("value")) != item["new_value"]:
                raise AIAgentError(
                    f"写回后复核失败: {item['target']}",
                    code="post_verify_failed",
                )

    def apply(self, session_id: str, *, approved: bool) -> dict:
        if approved is not True:
            raise AIAgentError(
                "应用修改必须显式审批", code="approval_required"
            )
        session = self._load_session(session_id)
        if session.get("status") != "pending_approval":
            raise AIAgentError(
                f"当前会话状态不允许应用: {session.get('status')}",
                code="invalid_status",
                status_code=409,
            )
        path = self._session_path(session)
        edits = (session.get("plan") or {}).get("edits") or []
        with _AI_WRITE_LOCK:
            self._check_base(session, path)
            self.path = path
            self.profile = str(
                (session.get("plan") or {}).get("summary", {}).get("profile") or ""
            ) or None
            preview = self._dry_run(edits)
            result = modify_input_fields(
                path,
                _edit_pairs(edits),
                apply=True,
                input_format=self.profile,
            )
            if not result.get("ok"):
                self.audit.append_event(
                    session_id, "apply_failed", str(result.get("error") or "写回失败")
                )
                raise AIAgentError(
                    str(result.get("error") or "写回失败"),
                    code="apply_failed",
                    details={"result": result},
                )
            try:
                self._verify_applied(edits)
            except Exception as exc:
                snapshot = self.audit.snapshot_path(session)
                _atomic_write(path, snapshot.read_bytes())
                self.audit.append_event(
                    session_id, "auto_rolled_back", f"写回复核失败: {exc}"
                )
                raise AIAgentError(
                    f"写回后复核失败，已自动恢复原文件: {exc}",
                    code="post_verify_failed",
                    status_code=500,
                ) from exc
            applied_bytes = path.read_bytes()
            applied_hash = _sha256(applied_bytes)
            updated = self.audit.update(
                session_id,
                status="applied",
                applied_sha256=applied_hash,
                result={
                    "diff": result.get("diff") or preview.get("diff") or "",
                    "count": len(edits),
                    "path": session.get("path"),
                },
            )
            self.audit.append_event(session_id, "applied", "用户审批后已写回输入卡")
        return {
            "ok": True,
            "session_id": session_id,
            "status": "applied",
            "path": session.get("path"),
            "count": len(edits),
            "diff": result.get("diff") or preview.get("diff") or "",
            "applied_sha256": applied_hash,
            "updated_at": updated["updated_at"],
        }

    def rollback(self, session_id: str, *, approved: bool) -> dict:
        if approved is not True:
            raise AIAgentError(
                "回滚必须显式审批", code="approval_required"
            )
        session = self._load_session(session_id)
        if session.get("status") != "applied":
            raise AIAgentError(
                f"当前会话状态不允许回滚: {session.get('status')}",
                code="invalid_status",
                status_code=409,
            )
        path = self._session_path(session)
        snapshot = self.audit.snapshot_path(session)
        with _AI_WRITE_LOCK:
            if not path.is_file():
                raise AIAgentError("输入卡已不存在", code="input_not_found")
            current_hash = _sha256(path.read_bytes())
            if current_hash != session.get("applied_sha256"):
                raise AIAgentError(
                    "输入卡在 AI 写回后又被修改，不能自动回滚",
                    code="stale_rollback",
                    status_code=409,
                )
            _atomic_write(path, snapshot.read_bytes())
            if _sha256(path.read_bytes()) != session.get("base_sha256"):
                raise AIAgentError(
                    "回滚后文件哈希与原始快照不一致",
                    code="rollback_verify_failed",
                    status_code=500,
                )
            updated = self.audit.update(
                session_id,
                status="rolled_back",
                rolled_back_at=utc_now(),
            )
            self.audit.append_event(session_id, "rolled_back", "已从快照恢复输入卡")
        return {
            "ok": True,
            "session_id": session_id,
            "status": "rolled_back",
            "path": session.get("path"),
            "updated_at": updated["updated_at"],
        }

    def audit_payload(self, session_id: str) -> dict:
        session = self._load_session(session_id)
        return {"ok": True, **session}


def _new_agent(project) -> InputEditAgent:
    return InputEditAgent(project)


def ai_capabilities(project) -> dict:
    return _new_agent(project).capabilities()


def plan_input_edit(
    project,
    path: str | Path,
    *,
    instruction: str = "",
    edits: list[dict] | None = None,
    profile: str = "",
) -> dict:
    return _new_agent(project).plan(
        path, instruction=instruction, edits=edits, profile=profile
    )


def preview_input_plan(project, session_id: str) -> dict:
    return _new_agent(project).preview(session_id)


def apply_input_plan(project, session_id: str, *, approved: bool) -> dict:
    return _new_agent(project).apply(session_id, approved=approved)


def rollback_input_plan(project, session_id: str, *, approved: bool) -> dict:
    return _new_agent(project).rollback(session_id, approved=approved)


def ai_audit(project, session_id: str) -> dict:
    return _new_agent(project).audit_payload(session_id)
