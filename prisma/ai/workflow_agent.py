"""Approval-gated end-to-end test workflow orchestration."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tempfile
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import yaml
from openpyxl import Workbook, load_workbook

from ai.input_agent import AIAgentError
from ai.skills import require_skill, skill_capabilities
from api.script_wizard import (
    MAX_CASES,
    ScriptWizardError,
    build_cases,
    normalize_spec,
    wizard_defaults,
)
from common.input_deck_parser import search_input_file
from common.results import ExecutionSummary, utc_now
from common.util_prisma import CONFIG_PATH, ROOT, read_config
from run_prisma.executor import execute_testcase


RESULT_HEADERS = ("编号", "期望值", "实际值", "偏差", "结论", "期望状态")
SCRIPT_HEADERS = (
    "编号",
    "运行目录",
    "action",
    "object",
    "参数1",
    "参数2",
    "参数3",
    "参数4",
)
_SAFE_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_WORKFLOW_LOCK = threading.RLock()
_TERMINAL_RUN_STATUSES = {"succeeded", "failed"}
_ROLLBACK_STATUSES = {"applied", *_TERMINAL_RUN_STATUSES}
_WORKBOOK_TIMESTAMP = datetime(2000, 1, 1)
_ZIP_TIMESTAMP = (2000, 1, 1, 0, 0, 0)
_CORE_PROPERTIES_NS = {
    "cp": "http://schemas.openxmlformats.org/package/2006/metadata/core-properties",
    "dc": "http://purl.org/dc/elements/1.1/",
    "dcterms": "http://purl.org/dc/terms/",
    "xsi": "http://www.w3.org/2001/XMLSchema-instance",
}


class WorkflowAgentError(AIAgentError):
    """Raised when a workflow request is invalid, stale, or unsafe."""


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _normalize_core_properties(data: bytes) -> bytes:
    for prefix, namespace in _CORE_PROPERTIES_NS.items():
        ET.register_namespace(prefix, namespace)
    root = ET.fromstring(data)
    for field in ("created", "modified"):
        element = root.find(f"dcterms:{field}", _CORE_PROPERTIES_NS)
        if element is not None:
            element.text = "2000-01-01T00:00:00Z"
    return ET.tostring(
        root,
        encoding="utf-8",
        xml_declaration=True,
    )


def _workbook_bytes(workbook: Workbook) -> bytes:
    workbook.properties.created = _WORKBOOK_TIMESTAMP
    workbook.properties.modified = _WORKBOOK_TIMESTAMP
    stream = io.BytesIO()
    try:
        workbook.save(stream)
    finally:
        workbook.close()

    source_stream = io.BytesIO(stream.getvalue())
    normalized_stream = io.BytesIO()
    with ZipFile(source_stream, "r") as source:
        with ZipFile(
            normalized_stream,
            "w",
            compression=ZIP_DEFLATED,
            compresslevel=9,
        ) as target:
            for source_info in source.infolist():
                target_info = ZipInfo(
                    source_info.filename,
                    date_time=_ZIP_TIMESTAMP,
                )
                target_info.compress_type = ZIP_DEFLATED
                target_info.create_system = source_info.create_system
                target_info.external_attr = source_info.external_attr
                target_info.internal_attr = source_info.internal_attr
                target_info.flag_bits = source_info.flag_bits
                payload = source.read(source_info.filename)
                if source_info.filename == "docProps/core.xml":
                    payload = _normalize_core_properties(payload)
                target.writestr(
                    target_info,
                    payload,
                )
    return normalized_stream.getvalue()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.prisma-workflow-",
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


def _relative_path(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError as exc:
        raise WorkflowAgentError(
            "工作流文件必须位于当前项目内",
            code="invalid_workflow_path",
        ) from exc


def _as_int(
    value: Any,
    label: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = _text(value)
    if not raw:
        return default
    try:
        number = int(float(raw))
    except (TypeError, ValueError) as exc:
        raise WorkflowAgentError(
            f"{label}必须是整数: {raw}",
            code="invalid_workflow_spec",
        ) from exc
    if number < minimum or number > maximum:
        raise WorkflowAgentError(
            f"{label}必须在 {minimum} ~ {maximum} 之间: {number}",
            code="invalid_workflow_spec",
        )
    return number


def _split_values(value: Any, count: int, label: str) -> list[str]:
    if isinstance(value, (list, tuple)):
        values = [_text(item) for item in value]
    else:
        values = [
            item.strip()
            for item in re.split(r"\s*[、,，]\s*|\s+", _text(value))
            if item.strip()
        ]
    if len(values) != count:
        raise WorkflowAgentError(
            f"{label}必须提供 {count} 个按用例对应的值，实际为 {len(values)} 个",
            code="invalid_workflow_values",
            details={"expected": count, "actual": len(values)},
        )
    if any(not item for item in values):
        raise WorkflowAgentError(
            f"{label}不能包含空值",
            code="invalid_workflow_values",
        )
    return values


def _result_workbook_bytes(cases: list[dict], checks: list[dict]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "testcheck"
    sheet.append(list(RESULT_HEADERS))
    for index, case in enumerate(cases):
        expected_parts = []
        for check in checks:
            value = check["values"][index]
            if len(checks) == 1:
                expected_parts.append(value)
            else:
                expected_parts.append(f"{check['target']}={value}")
        sheet.append([
            str(case.get("no") or ""),
            "；".join(expected_parts),
            None,
            None,
            None,
            "运行成功",
        ])
    return _workbook_bytes(workbook)


def _script_bytes(cases: list[dict]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "testcase"
    sheet.append(list(SCRIPT_HEADERS))
    row_number = 2
    for case in cases:
        rows = case.get("rows") or []
        start = row_number
        for row in rows:
            sheet.cell(row_number, 1, case.get("no") or "")
            for index in range(7):
                value = row[index] if index < len(row) else ""
                sheet.cell(row_number, index + 2, "" if value is None else str(value))
            row_number += 1
        if row_number - 1 > start:
            sheet.merge_cells(
                start_row=start,
                start_column=1,
                end_row=row_number - 1,
                end_column=1,
            )
    return _workbook_bytes(workbook)


def _verify_script_bytes(data: bytes, cases: list[dict]) -> None:
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        if workbook.sheetnames != ["testcase"]:
            raise WorkflowAgentError(
                "工作流剧本缺少 testcase 工作表",
                code="workflow_verify_failed",
            )
        rows = list(workbook["testcase"].iter_rows(values_only=True))
        expected = [list(SCRIPT_HEADERS)]
        for case in cases:
            for index, row in enumerate(case.get("rows") or []):
                expected.append([
                    str(case.get("no") or "") if index == 0 else None,
                    *["" if value is None else str(value) for value in row],
                ])
        actual = [
            ["" if value is None else str(value) for value in row]
            for row in rows
        ]
        normalized_expected = [
            ["" if value is None else str(value) for value in row]
            for row in expected
        ]
        if actual != normalized_expected:
            raise WorkflowAgentError(
                "工作流剧本写回复核失败",
                code="workflow_verify_failed",
            )
    finally:
        workbook.close()


class WorkflowAgent:
    def __init__(self, project, library=None):
        self.project = project
        self.library = library
        self.root = Path(project.root).resolve()
        self.workflow_root = self.root / ".prisma" / "ai" / "workflows"
        self.data_root = self.root / "data" / "ai_workflows"

    def capabilities(self) -> dict:
        payload = skill_capabilities(self.project)
        defaults = wizard_defaults(self.project, self.library)
        config_path = self._project_config_path()
        config = read_config(config_path)
        payload.update({
            "project": {
                "id": self.project.id,
                "name": self.project.name,
                "software_key": self.project.software_key,
            },
            "defaults": {
                "input_card": defaults.get("input_card"),
                "inputs": defaults.get("inputs") or [],
                "run_mode": _text(config.get("runMode")) or "simulate",
                "max_workers": int(config.get("maxWorkers") or 0),
                "count": 1,
                "prefix": "WF",
            },
            "result_headers": list(RESULT_HEADERS),
        })
        return payload

    def _project_config_path(self) -> Path:
        return CONFIG_PATH if getattr(self.project, "legacy", False) else (
            self.root / "config.yaml"
        )

    def _normalize_session_id(self, session_id: str) -> str:
        value = _text(session_id)
        if not value or not _SAFE_SESSION_ID.fullmatch(value):
            raise WorkflowAgentError(
                "工作流会话编号无效",
                code="invalid_session",
            )
        return value

    def _session_dir(self, session_id: str) -> Path:
        normalized = self._normalize_session_id(session_id)
        path = (self.workflow_root / normalized).resolve()
        try:
            path.relative_to(self.workflow_root.resolve())
        except ValueError as exc:
            raise WorkflowAgentError(
                "工作流会话路径越界",
                code="invalid_session",
            ) from exc
        return path

    def _session_path(self, session_id: str) -> Path:
        return self._session_dir(session_id) / "session.json"

    def _read_session(self, session_id: str) -> dict:
        with _WORKFLOW_LOCK:
            path = self._session_path(session_id)
            if not path.is_file():
                raise WorkflowAgentError(
                    f"工作流会话不存在: {session_id}",
                    code="session_not_found",
                    status_code=404,
                )
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise WorkflowAgentError(
                    "工作流会话无法读取",
                    code="invalid_session",
                    status_code=500,
                ) from exc
            if not isinstance(payload, dict):
                raise WorkflowAgentError(
                    "工作流会话格式无效",
                    code="invalid_session",
                    status_code=500,
                )
            return payload

    def _write_session(self, session: dict) -> None:
        with _WORKFLOW_LOCK:
            session["updated_at"] = _utc_now()
            data = (
                json.dumps(session, ensure_ascii=False, indent=2) + "\n"
            ).encode("utf-8")
            _atomic_write(self._session_path(session["session_id"]), data)

    def _append_event(
        self,
        session: dict,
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

    def _input_card(self, value: Any, defaults: dict) -> tuple[str, Path]:
        text = _text(value) or _text(defaults.get("input_card"))
        text = text.replace("\\", "/")
        if text.lower().startswith("inputs/"):
            text = text[7:]
        candidate = Path(text)
        inputs_root = (self.root / "inputs").resolve()
        if not text or candidate.is_absolute() or ".." in candidate.parts:
            raise WorkflowAgentError(
                "输入卡必须是当前项目 inputs 目录内的相对路径",
                code="invalid_input_card",
            )
        path = (inputs_root / candidate).resolve()
        try:
            relative = path.relative_to(inputs_root)
        except ValueError as exc:
            raise WorkflowAgentError(
                "输入卡路径越界",
                code="invalid_input_card",
            ) from exc
        if not path.is_file():
            raise WorkflowAgentError(
                f"输入卡不存在: inputs/{relative.as_posix()}",
                code="input_not_found",
            )
        return relative.as_posix(), path

    def _validate_variables(
        self,
        items: Any,
        *,
        count: int,
        default_card: str,
    ) -> tuple[list[dict], dict[str, str]]:
        if items is None:
            return [], {}
        if not isinstance(items, list):
            raise WorkflowAgentError(
                "variables 必须是数组",
                code="invalid_workflow_spec",
            )
        variables = []
        input_hashes = {}
        seen = set()
        for index, item in enumerate(items, 1):
            if not isinstance(item, dict):
                raise WorkflowAgentError(
                    f"第 {index} 个变量项必须是对象",
                    code="invalid_workflow_spec",
                )
            card, card_path = self._input_card(
                item.get("card") or default_card,
                {"input_card": default_card},
            )
            target = _text(item.get("target") or item.get("query"))
            if not target:
                raise WorkflowAgentError(
                    f"第 {index} 个变量项缺少 target",
                    code="invalid_workflow_spec",
                )
            result = search_input_file(
                card_path,
                target,
                limit=1000,
                search_all=True,
                display_path=card,
            )
            if not result.get("ok"):
                raise WorkflowAgentError(
                    _text(result.get("error")) or "输入卡变量检索失败",
                    code="input_search_failed",
                )
            exact = [
                row
                for row in result.get("results") or []
                if _text(row.get("target")) == target
            ]
            if len(exact) != 1:
                raise WorkflowAgentError(
                    f"输入卡中不存在唯一的变量定位: {target}",
                    code="target_not_found",
                    details={"target": target, "card": card},
                )
            key = (card, target)
            if key in seen:
                raise WorkflowAgentError(
                    f"变量定位重复: {card}/{target}",
                    code="duplicate_target",
                )
            seen.add(key)
            values = _split_values(
                item.get("values"),
                count,
                f"变量 {target}",
            )
            variables.append({
                "target": target,
                "card": card,
                "values": values,
            })
            input_hashes[card] = _sha256(card_path.read_bytes())
        return variables, input_hashes

    def _validate_checks(self, items: Any, *, count: int) -> list[dict]:
        if items is None:
            return []
        if not isinstance(items, list):
            raise WorkflowAgentError(
                "checks 必须是数组",
                code="invalid_workflow_spec",
            )
        checks = []
        seen = set()
        for index, item in enumerate(items, 1):
            if not isinstance(item, dict):
                raise WorkflowAgentError(
                    f"第 {index} 个检查项必须是对象",
                    code="invalid_workflow_spec",
                )
            target = _text(item.get("target") or item.get("keyword"))
            if not target:
                raise WorkflowAgentError(
                    f"第 {index} 个检查项缺少 target",
                    code="invalid_workflow_spec",
                )
            if target in seen:
                raise WorkflowAgentError(
                    f"检查项重复: {target}",
                    code="duplicate_check",
                )
            seen.add(target)
            checks.append({
                "target": target,
                "values": _split_values(
                    item.get("values"),
                    count,
                    f"检查项 {target}",
                ),
            })
        return checks

    def _config_snapshot(
        self,
        *,
        script_path: str,
        result_path: str,
        run_mode: str,
        max_workers: int,
    ) -> dict:
        source = read_config(self._project_config_path())
        config = dict(source)
        config.update({
            "dataConfigPath": script_path,
            "checkConfigPath": result_path,
            "softwareType": self.project.software_key,
            "runMode": run_mode,
            "maxWorkers": max_workers,
        })
        return config

    def plan(
        self,
        *,
        skill_id: str = "",
        intent: dict | None = None,
        instruction: str = "",
        run_mode: str = "",
        max_workers: Any = None,
    ) -> dict:
        if intent is not None and not isinstance(intent, dict):
            raise WorkflowAgentError(
                "intent 必须是对象",
                code="invalid_workflow_spec",
            )
        intent = dict(intent or {})
        skill = require_skill(self.project, skill_id)
        defaults = wizard_defaults(self.project, self.library)
        input_card, input_path = self._input_card(
            intent.get("input_card"),
            defaults,
        )
        count = _as_int(
            intent.get("count"),
            "用例数量",
            1,
            1,
            MAX_CASES,
        )
        variables, input_hashes = self._validate_variables(
            intent.get("variables") or [],
            count=count,
            default_card=input_card,
        )
        checks = self._validate_checks(intent.get("checks") or [], count=count)
        if not input_hashes:
            input_hashes[input_card] = _sha256(input_path.read_bytes())

        requested_mode = _text(run_mode) or _text(intent.get("run_mode"))
        if not requested_mode:
            requested_mode = _text(
                read_config(self._project_config_path()).get("runMode")
            ) or "simulate"
        if requested_mode not in {"simulate", "real"}:
            raise WorkflowAgentError(
                f"不支持的运行模式: {requested_mode}",
                code="invalid_workflow_spec",
            )
        workers = _as_int(
            max_workers if max_workers is not None else intent.get("max_workers"),
            "并发数",
            1,
            1,
            64,
        )

        session_id = (
            f"wf-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:8]}"
        )
        script_path = f"data/ai_workflows/{session_id}.xlsx"
        result_path = f"data/ai_workflows/{session_id}_results.xlsx"
        spec_input = {
            "software_key": self.project.software_key,
            "executable": intent.get("executable") or defaults.get("executable"),
            "input_card": input_card,
            "output": intent.get("output") or defaults.get("output"),
            "timeout": intent.get("timeout") or defaults.get("timeout"),
            "prefix": _text(intent.get("prefix")) or "WF",
            "count": count,
            "start": _as_int(intent.get("start"), "起始编号", 1, 1, 9999),
            "run_dir_template": (
                _text(intent.get("run_dir_template"))
                or _text(defaults.get("run_dir_template"))
                or "test_cases/{case}"
            ),
            "variables": variables,
            "checks": checks,
        }
        try:
            spec = normalize_spec(spec_input, self.project, self.library)
            cases = build_cases(spec, self.project, self.library)
        except (ScriptWizardError, ValueError) as exc:
            raise WorkflowAgentError(
                str(exc),
                code="invalid_workflow_spec",
            ) from exc

        config = self._config_snapshot(
            script_path=script_path,
            result_path=result_path,
            run_mode=requested_mode,
            max_workers=workers,
        )
        config_bytes = yaml.safe_dump(
            config,
            allow_unicode=True,
            sort_keys=False,
        ).encode("utf-8")
        result_bytes = _result_workbook_bytes(cases, checks)
        script_bytes = _script_bytes(cases)
        _verify_script_bytes(script_bytes, cases)
        cases_sha256 = _sha256(_json_bytes(cases))
        approvals = {
            "script": {
                "required": True,
                "sha256": cases_sha256,
                "label": f"{len(cases)} 个用例 / {sum(len(case['rows']) for case in cases)} 个步骤",
            },
            "result_table": {
                "required": True,
                "sha256": _sha256(result_bytes),
                "label": result_path,
            },
            "config_snapshot": {
                "required": True,
                "sha256": _sha256(config_bytes),
                "label": f"{requested_mode} / {workers} 并发",
            },
        }
        created_at = _utc_now()
        session = {
            "schema_version": 1,
            "session_id": session_id,
            "project_id": self.project.id,
            "project_root": str(self.root),
            "skill": skill.to_dict(),
            "status": "pending_approval",
            "created_at": created_at,
            "updated_at": created_at,
            "instruction": _text(instruction),
            "summary": {
                "case_count": len(cases),
                "step_count": sum(len(case.get("rows") or []) for case in cases),
                "variable_count": len(variables),
                "check_count": len(checks),
                "software_key": spec.get("software_key"),
                "input_card": input_card,
                "script_path": script_path,
                "result_path": result_path,
                "config_path": (
                    f".prisma/ai/workflows/{session_id}/config.yaml"
                ),
                "run_mode": requested_mode,
                "max_workers": workers,
            },
            "spec": spec,
            "cases": cases,
            "hashes": {
                "script": _sha256(script_bytes),
                "result_table": _sha256(result_bytes),
                "config_snapshot": _sha256(config_bytes),
                "cases": cases_sha256,
                "source_inputs": input_hashes,
            },
            "approvals": approvals,
            "artifacts": {
                "script": script_path,
                "result_table": result_path,
                "config_snapshot": (
                    f".prisma/ai/workflows/{session_id}/config.yaml"
                ),
            },
            "applied": {},
            "attempts": [],
            "execution": None,
            "diagnosis": None,
            "events": [],
        }
        self._append_event(session, "planned", "已生成全流程预检计划")
        with _WORKFLOW_LOCK:
            self._write_session(session)
        return {
            "ok": True,
            "session_id": session_id,
            "status": "pending_approval",
            "skill": session["skill"],
            "summary": session["summary"],
            "approvals": approvals,
            "cases": cases,
            "warnings": self._warnings(cases, variables, checks, requested_mode),
            "requires_approval": True,
        }

    def _warnings(
        self,
        cases: list[dict],
        variables: list[dict],
        checks: list[dict],
        run_mode: str,
    ) -> list[str]:
        warnings = []
        if run_mode == "real":
            warnings.append("本次将启动真实求解器，请确认执行审批和机器资源")
        if len(cases) > 10:
            warnings.append(f"本次包含 {len(cases)} 个用例，请确认运行耗时")
        if variables:
            warnings.append("修改只作用于每个用例运行目录中的输入卡副本")
        if checks:
            warnings.append("检查期望值必须来自用户或现有结果表，Skill 不会自行补充")
        return warnings

    def _artifact_path(self, session: dict, name: str) -> Path:
        raw = _text((session.get("artifacts") or {}).get(name))
        if not raw:
            raise WorkflowAgentError(
                f"工作流缺少 {name} 产物",
                code="invalid_workflow_artifact",
            )
        candidate = Path(raw.replace("\\", "/"))
        if candidate.is_absolute() or ".." in candidate.parts:
            raise WorkflowAgentError(
                "工作流产物路径越界",
                code="invalid_workflow_path",
            )
        path = (self.root / candidate).resolve()
        try:
            path.relative_to(self.root)
        except ValueError as exc:
            raise WorkflowAgentError(
                "工作流产物路径越界",
                code="invalid_workflow_path",
            ) from exc
        if name == "config_snapshot":
            try:
                path.relative_to(self._session_dir(session["session_id"]))
            except ValueError as exc:
                raise WorkflowAgentError(
                    "配置快照必须位于工作流会话目录",
                    code="invalid_workflow_path",
                ) from exc
        elif path.parts and ".prisma" in path.parts:
            raise WorkflowAgentError(
                "剧本和结果表不能写入平台内部目录",
                code="invalid_workflow_path",
            )
        return path

    def _verify_skill(self, session: dict) -> None:
        stored = session.get("skill") or {}
        skill = require_skill(self.project, _text(stored.get("id")))
        if skill.sha256 != _text(stored.get("sha256")):
            raise WorkflowAgentError(
                "Skill 注册版本在计划后发生变化，请重新规划",
                code="stale_workflow",
                status_code=409,
            )

    def _rebuild_plan_bytes(
        self,
        session: dict,
    ) -> tuple[list[dict], bytes, bytes, bytes]:
        try:
            cases = build_cases(
                session.get("spec") or {},
                self.project,
                self.library,
            )
        except (ScriptWizardError, ValueError) as exc:
            raise WorkflowAgentError(
                str(exc),
                code="stale_workflow",
                status_code=409,
            ) from exc
        cases_hash = _sha256(_json_bytes(cases))
        if cases_hash != (session.get("hashes") or {}).get("cases"):
            raise WorkflowAgentError(
                "当前软件库或工作流规格已变化，请重新规划",
                code="stale_workflow",
                status_code=409,
            )
        checks = list((session.get("spec") or {}).get("checks") or [])
        script_bytes = _script_bytes(cases)
        result_bytes = _result_workbook_bytes(cases, checks)
        summary = session.get("summary") or {}
        config = self._config_snapshot(
            script_path=_text(summary.get("script_path")),
            result_path=_text(summary.get("result_path")),
            run_mode=_text(summary.get("run_mode")),
            max_workers=int(summary.get("max_workers") or 1),
        )
        config_bytes = yaml.safe_dump(
            config,
            allow_unicode=True,
            sort_keys=False,
        ).encode("utf-8")
        expected = session.get("hashes") or {}
        actual = {
            "script": _sha256(script_bytes),
            "result_table": _sha256(result_bytes),
            "config_snapshot": _sha256(config_bytes),
        }
        for name, digest in actual.items():
            if digest != expected.get(name):
                raise WorkflowAgentError(
                    f"{name} 的计划哈希已变化，请重新规划",
                    code="stale_workflow",
                    status_code=409,
                )
        return cases, script_bytes, result_bytes, config_bytes

    def _verify_source_inputs(self, session: dict) -> None:
        expected = (session.get("hashes") or {}).get("source_inputs") or {}
        for card, digest in expected.items():
            _, path = self._input_card(card, {})
            if _sha256(path.read_bytes()) != digest:
                raise WorkflowAgentError(
                    f"源输入卡在计划后已修改: inputs/{card}",
                    code="stale_workflow",
                    status_code=409,
                )

    def apply(self, session_id: str, *, approvals: Any) -> dict:
        if not isinstance(approvals, dict):
            raise WorkflowAgentError(
                "应用工作流必须分别审批剧本、结果表和配置快照",
                code="approval_required",
            )
        required = ("script", "result_table", "config_snapshot")
        missing = [name for name in required if approvals.get(name) is not True]
        if missing:
            raise WorkflowAgentError(
                "应用工作流必须分别审批剧本、结果表和配置快照",
                code="approval_required",
                details={"missing": missing},
            )
        with _WORKFLOW_LOCK:
            session = self._read_session(session_id)
            if session.get("status") != "pending_approval":
                raise WorkflowAgentError(
                    f"当前会话状态不允许应用: {session.get('status')}",
                    code="invalid_status",
                    status_code=409,
                )
            self._verify_skill(session)
            self._verify_source_inputs(session)
            cases, script_bytes, result_bytes, config_bytes = (
                self._rebuild_plan_bytes(session)
            )
            _verify_script_bytes(script_bytes, cases)
            script_path = self._artifact_path(session, "script")
            result_path = self._artifact_path(session, "result_table")
            config_path = self._artifact_path(session, "config_snapshot")
            for path in (script_path, result_path, config_path):
                if path.exists():
                    raise WorkflowAgentError(
                        f"工作流产物已存在，请重新规划: {_relative_path(self.root, path)}",
                        code="workflow_artifact_exists",
                        status_code=409,
                    )
            written = []
            try:
                _atomic_write(script_path, script_bytes)
                written.append(script_path)
                _atomic_write(result_path, result_bytes)
                written.append(result_path)
                _atomic_write(config_path, config_bytes)
                written.append(config_path)
            except Exception as exc:
                for path in reversed(written):
                    path.unlink(missing_ok=True)
                self._append_event(
                    session,
                    "apply_failed",
                    f"应用失败，已清理本次产物: {exc}",
                )
                self._write_session(session)
                raise WorkflowAgentError(
                    f"应用工作流失败: {exc}",
                    code="workflow_apply_failed",
                    status_code=500,
                ) from exc
            session["status"] = "applied"
            session["applied"] = {
                "script": _sha256(script_bytes),
                "result_table": _sha256(result_bytes),
                "config_snapshot": _sha256(config_bytes),
                "applied_at": _utc_now(),
            }
            self._append_event(
                session,
                "applied",
                "三项审批通过，已写入工作流剧本、结果表和配置快照",
            )
            self._write_session(session)
        return {
            "ok": True,
            "session_id": session["session_id"],
            "status": session["status"],
            "summary": session["summary"],
            "applied": session["applied"],
        }

    def _verify_applied(self, session: dict) -> None:
        applied = session.get("applied") or {}
        for name in ("script", "result_table", "config_snapshot"):
            path = self._artifact_path(session, name)
            if not path.is_file():
                raise WorkflowAgentError(
                    f"工作流产物不存在: {_relative_path(self.root, path)}",
                    code="workflow_artifact_missing",
                    status_code=409,
                )
            actual = _sha256(path.read_bytes())
            expected = {_text(applied.get(name))}
            if name == "result_table":
                last_execution = session.get("last_execution") or {}
                last_digest = _text(last_execution.get("result_table"))
                if last_digest:
                    expected.add(last_digest)
            if actual not in expected:
                raise WorkflowAgentError(
                    f"工作流产物已被修改，不能继续执行: {_relative_path(self.root, path)}",
                    code="stale_workflow",
                    status_code=409,
                )

    def run(
        self,
        session_id: str,
        *,
        execution_approved: bool,
        state: dict | None = None,
        state_lock: threading.RLock | None = None,
        executor: Callable[..., Any] | None = None,
        progress_cb: Callable[..., Any] | None = None,
    ) -> dict:
        if execution_approved is not True:
            raise WorkflowAgentError(
                "每次执行都必须单独审批",
                code="execution_approval_required",
            )
        with _WORKFLOW_LOCK:
            session = self._read_session(session_id)
            if session.get("status") not in _ROLLBACK_STATUSES:
                raise WorkflowAgentError(
                    f"当前会话状态不允许执行: {session.get('status')}",
                    code="invalid_status",
                    status_code=409,
                )
            self._verify_skill(session)
            self._verify_applied(session)
            if state is not None:
                lock = state_lock or _WORKFLOW_LOCK
                with lock:
                    if state.get("running"):
                        raise WorkflowAgentError(
                            "已有任务在运行",
                            code="run_busy",
                            status_code=409,
                        )
                    state["running"] = True
                    state["stop_event"] = state.get(
                        "stop_event", threading.Event()
                    )
                    state["stop_event"].clear()
                    state["order"] = [
                        str(case.get("no") or "")
                        for case in session.get("cases") or []
                    ]
                    state["steps"] = {
                        str(case.get("no") or ""): {
                            "index": 0,
                            "total": len(case.get("rows") or []),
                            "ok": True,
                            "done": False,
                        }
                        for case in session.get("cases") or []
                    }
                    state["summary"] = None
                    state["project_id"] = self.project.id
                    state["run_id"] = None
                    state["reports"] = None
                    state["report_directory"] = None
                    state["html_report"] = None
                    state["exit_code"] = None
                    state["execution_summary"] = None
            attempt = {
                "attempt": len(session.get("attempts") or []) + 1,
                "approved_at": _utc_now(),
                "status": "running",
                "run_id": "",
            }
            session.setdefault("attempts", []).append(attempt)
            session["status"] = "running"
            self._append_event(
                session,
                "run_approved",
                f"第 {attempt['attempt']} 次执行已单独审批",
            )
            self._write_session(session)

        script_path = self._artifact_path(session, "script")
        result_path = self._artifact_path(session, "result_table")
        config_path = self._artifact_path(session, "config_snapshot")
        runner = executor or execute_testcase
        stop_event = (
            state.get("stop_event") if state is not None else threading.Event()
        )

        def progress(case_no, index, total, ok):
            if progress_cb is not None:
                progress_cb(case_no, index, total, ok)
            if state is not None:
                step = state.get("steps", {}).get(str(case_no))
                if step is not None:
                    step["index"] = index
                    step["total"] = total
                    step["ok"] = bool(ok)
                    step["done"] = (not ok) or index >= total

        def worker():
            started_at = utc_now()
            try:
                summary = runner(
                    file_path=str(script_path),
                    max_workers=int(
                        (session.get("summary") or {}).get("max_workers") or 1
                    ),
                    stop_event=stop_event,
                    progress_cb=progress,
                    project_root=self.root,
                    config_path=str(config_path),
                    return_summary=True,
                )
                if not isinstance(summary, ExecutionSummary):
                    if isinstance(summary, dict):
                        summary = ExecutionSummary(
                            results=summary.get("results") or {},
                            outcomes={},
                            run_id=_text(summary.get("run_id")),
                            started_at=_text(summary.get("started_at")),
                            finished_at=_text(summary.get("finished_at")),
                            duration_seconds=float(
                                summary.get("duration_seconds") or 0
                            ),
                            fatal_error=_text(summary.get("fatal_error")),
                            report_error=_text(summary.get("report_error")),
                        )
                    else:
                        raise TypeError("executor 未返回 ExecutionSummary")
            except Exception as exc:
                finished_at = utc_now()
                summary = ExecutionSummary(
                    results={},
                    outcomes={},
                    run_id=f"workflow-error-{uuid4().hex[:12]}",
                    started_at=started_at,
                    finished_at=finished_at,
                    fatal_error=f"{type(exc).__name__}: {exc}",
                )
            payload = summary.to_dict()
            with _WORKFLOW_LOCK:
                current = self._read_session(session["session_id"])
                attempts = current.setdefault("attempts", [])
                if attempts:
                    attempts[-1].update({
                        "status": "succeeded" if summary.exit_code == 0 else "failed",
                        "run_id": summary.run_id,
                        "exit_code": summary.exit_code,
                        "finished_at": summary.finished_at,
                    })
                current["status"] = (
                    "succeeded" if summary.exit_code == 0 else "failed"
                )
                current["execution"] = payload
                current["last_execution"] = {
                    "result_table": (
                        _sha256(result_path.read_bytes())
                        if result_path.is_file()
                        else ""
                    ),
                    "run_id": summary.run_id,
                    "status": current["status"],
                    "finished_at": summary.finished_at or utc_now(),
                }
                current["diagnosis"] = None
                self._append_event(
                    current,
                    current["status"],
                    f"执行结束，退出码 {summary.exit_code}",
                    run_id=summary.run_id,
                )
                self._write_session(current)
                if state is not None:
                    reports = payload.get("reports")
                    state["summary"] = dict(payload.get("results") or {})
                    state["run_id"] = payload.get("run_id")
                    state["reports"] = reports
                    state["report_directory"] = (
                        reports.get("directory") if reports else None
                    )
                    state["html_report"] = (
                        reports.get("html") if reports else None
                    )
                    state["exit_code"] = payload.get("exit_code")
                    state["execution_summary"] = payload
                    state["running"] = False

        threading.Thread(target=worker, daemon=True).start()
        return {
            "ok": True,
            "session_id": session["session_id"],
            "status": "running",
            "attempt": attempt["attempt"],
        }

    def status(self, session_id: str) -> dict:
        session = self._read_session(session_id)
        return {
            "ok": True,
            "session_id": session["session_id"],
            "status": session.get("status"),
            "summary": session.get("summary") or {},
            "skill": session.get("skill") or {},
            "attempts": session.get("attempts") or [],
            "execution": session.get("execution"),
            "last_execution": session.get("last_execution") or {},
            "diagnosis": session.get("diagnosis"),
            "artifacts": session.get("artifacts") or {},
            "updated_at": session.get("updated_at"),
        }

    def _read_check_records(self, outcome: dict) -> list[dict]:
        run_dir = _text(outcome.get("run_dir"))
        if not run_dir:
            return []
        path = Path(run_dir) / ".prisma" / "checks.jsonl"
        try:
            resolved = path.resolve()
            resolved.relative_to((self.root / "test_cases").resolve())
        except (OSError, ValueError):
            return []
        if not resolved.is_file():
            return []
        records = []
        try:
            for line in resolved.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines():
                if not line.strip():
                    continue
                item = json.loads(line)
                if isinstance(item, dict):
                    records.append(item)
        except (OSError, json.JSONDecodeError):
            return []
        return records

    def diagnose(self, session_id: str) -> dict:
        with _WORKFLOW_LOCK:
            session = self._read_session(session_id)
            execution = session.get("execution")
            if not isinstance(execution, dict):
                raise WorkflowAgentError(
                    "工作流尚未执行，无法诊断",
                    code="not_executed",
                    status_code=409,
                )
            diagnoses = []
            for case_no, raw_outcome in (
                execution.get("outcomes") or {}
            ).items():
                outcome = raw_outcome if isinstance(raw_outcome, dict) else {}
                if outcome.get("passed") and not outcome.get("error_message"):
                    continue
                failure_type = _text(outcome.get("failure_type")) or "unknown"
                records = [
                    item
                    for item in self._read_check_records(outcome)
                    if _text(item.get("case_no")) == str(case_no)
                ]
                suggestions = []
                if failure_type == "comparison":
                    suggestions.append("核对期望值、输出变量名和容差来源")
                elif failure_type == "execution":
                    suggestions.append("检查求解器、输入卡副本和运行日志")
                elif failure_type == "status":
                    suggestions.append("核对结果表中的期望状态与实际运行状态")
                elif failure_type:
                    suggestions.append("检查该用例最后完成的步骤和错误信息")
                diagnoses.append({
                    "case_no": str(case_no),
                    "failure_type": failure_type,
                    "failed_step": outcome.get("failed_step"),
                    "failed_action": outcome.get("failed_action"),
                    "error_message": outcome.get("error_message"),
                    "run_dir": outcome.get("run_dir"),
                    "checks": records,
                    "suggestions": suggestions,
                })
            fatal_error = _text(execution.get("fatal_error"))
            report_error = _text(execution.get("report_error"))
            if fatal_error:
                diagnoses.append({
                    "case_no": "",
                    "failure_type": "fatal",
                    "error_message": fatal_error,
                    "suggestions": ["检查配置快照、剧本路径和运行环境"],
                })
            if report_error:
                diagnoses.append({
                    "case_no": "",
                    "failure_type": "report",
                    "error_message": report_error,
                    "suggestions": ["检查报告目录权限和磁盘空间"],
                })
            result = {
                "ok": True,
                "session_id": session["session_id"],
                "status": session.get("status"),
                "diagnoses": diagnoses,
                "summary": {
                    "exit_code": execution.get("exit_code"),
                    "execution_failed": execution.get("execution_failed"),
                    "comparison_failed": execution.get("comparison_failed"),
                    "fatal_error": fatal_error,
                    "report_error": report_error,
                },
                "generated_at": _utc_now(),
            }
            session["diagnosis"] = result
            self._append_event(
                session,
                "diagnosed",
                f"已生成 {len(diagnoses)} 条诊断",
            )
            self._write_session(session)
            return result

    def rollback(self, session_id: str, *, approved: bool) -> dict:
        if approved is not True:
            raise WorkflowAgentError(
                "回滚工作流产物必须显式审批",
                code="approval_required",
            )
        with _WORKFLOW_LOCK:
            session = self._read_session(session_id)
            if session.get("status") not in _ROLLBACK_STATUSES:
                raise WorkflowAgentError(
                    f"当前会话状态不允许回滚: {session.get('status')}",
                    code="invalid_status",
                    status_code=409,
                )
            self._verify_applied(session)
            removed = []
            for name in ("script", "result_table", "config_snapshot"):
                path = self._artifact_path(session, name)
                path.unlink(missing_ok=True)
                removed.append(_relative_path(self.root, path))
            session["status"] = "rolled_back"
            self._append_event(
                session,
                "rolled_back",
                "已删除工作流生成的剧本、结果表和配置快照；源输入卡未修改",
                removed=removed,
            )
            self._write_session(session)
        return {
            "ok": True,
            "session_id": session["session_id"],
            "status": session["status"],
            "removed": removed,
            "note": "源输入卡、项目根 config.yaml 和 test_cases 运行目录未修改",
        }

    def audit(self, session_id: str) -> dict:
        return {"ok": True, **self._read_session(session_id)}


def workflow_capabilities(project, library=None) -> dict:
    return WorkflowAgent(project, library).capabilities()


def plan_workflow(
    project,
    *,
    skill_id: str = "",
    intent: dict | None = None,
    instruction: str = "",
    run_mode: str = "",
    max_workers: Any = None,
    library=None,
) -> dict:
    return WorkflowAgent(project, library).plan(
        skill_id=skill_id,
        intent=intent,
        instruction=instruction,
        run_mode=run_mode,
        max_workers=max_workers,
    )


def apply_workflow(project, session_id: str, *, approvals: Any, library=None) -> dict:
    return WorkflowAgent(project, library).apply(
        session_id,
        approvals=approvals,
    )


def run_workflow(
    project,
    session_id: str,
    *,
    execution_approved: bool,
    state: dict | None = None,
    state_lock: threading.RLock | None = None,
    executor: Callable[..., Any] | None = None,
    library=None,
) -> dict:
    return WorkflowAgent(project, library).run(
        session_id,
        execution_approved=execution_approved,
        state=state,
        state_lock=state_lock,
        executor=executor,
    )


def workflow_status(project, session_id: str, library=None) -> dict:
    return WorkflowAgent(project, library).status(session_id)


def diagnose_workflow(project, session_id: str, library=None) -> dict:
    return WorkflowAgent(project, library).diagnose(session_id)


def rollback_workflow(project, session_id: str, *, approved: bool, library=None) -> dict:
    return WorkflowAgent(project, library).rollback(session_id, approved=approved)


def workflow_audit(project, session_id: str, library=None) -> dict:
    return WorkflowAgent(project, library).audit(session_id)
