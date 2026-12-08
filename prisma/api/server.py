"""多软件自动化测试平台 HTTP API（纯标准库 + openpyxl，供 Tauri 前端调用）。"""

from __future__ import annotations

import argparse
import contextvars
import io
import json
import logging
import mimetypes
import os
import re
import shutil
import ssl
import tempfile
import threading
import time
import zipfile
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import yaml
from openpyxl import Workbook, load_workbook

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ai.input_agent import (
    AIAgentError,
    ai_audit,
    ai_capabilities,
    apply_input_plan,
    plan_input_edit,
    preview_input_plan,
    rollback_input_plan,
)
from ai.agent_runtime import AgentRuntime
from ai.config import load_ai_config
from ai.context_refs import (
    ContextReferenceError,
    context_categories,
    parse_references,
    resolve_reference,
    search_references,
)
from ai.script_agent import (
    create_script_generation,
    plan_script_generation,
    preview_script_generation,
    rollback_script_generation,
    script_audit,
    script_capabilities,
)
from ai.skills import (
    delete_skill,
    export_skill,
    import_skill,
    list_skills,
    save_skill,
)
from ai.workflow_agent import (
    apply_workflow,
    diagnose_workflow,
    plan_workflow,
    rollback_workflow,
    run_workflow,
    workflow_audit,
    workflow_capabilities,
    workflow_status,
)
from ai.byok import (
    BYOKError,
    activate_connection,
    build_test_config,
    build_connection_test_config,
    clear_byok,
    clear_all_connections,
    connection_store_public,
    delete_connection,
    get_byok_public,
    list_models,
    save_connection,
    set_byok,
)
from ai.provider import OpenAICompatibleProvider, ProviderError
from ai.model_ledger import query_model_calls, summarize_model_calls
from common.input_deck_parser import (
    FORMAT_PROFILES,
    parse_input_file as parse_generic_input_file,
    parse_input_text as parse_generic_input_text,
    search_input_file as _search_input_file,
)
from common.input_batch import (
    InputBatchError,
    copy_batch_inputs,
    list_batch_reports,
    new_batch_id,
    parse_batch_manifest,
    rollback_batch,
    scan_batch_inputs,
    write_batch_report,
)
from common.run_context import RunContext
from common.relap_input_parser import parse_relap_input_file, parse_relap_input_text
from common.results import ExecutionSummary, utc_now
from common.util_prisma import (
    CONFIG_PATH,
    ROOT,
    init_log,
    read_config,
    release_log_file,
    resolve_path,
)
from common.version_compare import (
    VersionCompareError,
    compare_reports,
    discover_reports,
)
from project_store import LEGACY_PROJECT_ID, Project, ProjectError, ProjectStore
from run_prisma.executor import execute_testcase
from software import (
    SoftwareAdapterError,
    SoftwareLibrary,
    SoftwareLibraryError,
    get_adapter,
    software_catalog,
)
from software.executables import resolve_executable
from api.script_wizard import (
    MAX_BATCH_CASES,
    ScriptWizardError,
    batch_script_paths,
    batch_size_value,
    build_batch_cases,
    build_batch_cases_from_data,
    build_cases,
    dedupe_batch_case_numbers,
    normalize_batch_spec,
    split_batch_cases,
    wizard_defaults,
)
from api.multiuser import (
    AuthError,
    SESSION_COOKIE,
    User,
    UserStore,
)
from keywords.keyword_store import (
    BUILTIN_KEYWORDS,
    COMMAND_IMPL,
    IMPL_CHOICES,
    KeywordError,
    all_keywords,
    delete_custom as delete_custom_keyword,
    find_custom as find_custom_keyword,
    save_custom as save_custom_keyword,
)

LOCK = threading.Lock()
SOFTWARE_LIBRARY = SoftwareLibrary()
STORE = ProjectStore(software_library=SOFTWARE_LIBRARY)
MULTIUSER = False
AUTH: UserStore | None = None


def _resolve_ui_root() -> Path:
    for candidate in (ROOT / "tauri-app" / "ui", ROOT / "ui"):
        if (candidate / "index.html").is_file() or (
            candidate / "login.html"
        ).is_file():
            return candidate
    return ROOT / "tauri-app" / "ui"


UI_ROOT = _resolve_ui_root()
SESSION_HOURS = 12.0
COOKIE_SECURE = False
ALLOWED_ORIGINS: set[str] = set()
CURRENT_USER: contextvars.ContextVar[User | None] = contextvars.ContextVar(
    "prisma_current_user", default=None
)
RUN_LOG_PROJECT: str | None = None
PROJECT_LOCKS: dict[str, threading.RLock] = {}
PROJECT_LOCKS_LOCK = threading.Lock()
LOGIN_FAILURES: dict[str, deque] = {}
LOGIN_FAILURES_LOCK = threading.Lock()
RUN_HISTORY: dict[str, dict] = {}
RUN_HISTORY_LOCK = threading.Lock()
STATE = {
    "running": False,
    "stop_event": threading.Event(),
    "order": [],
    "steps": {},
    "summary": None,
    "project_id": None,
    "run_id": None,
    "reports": None,
    "report_directory": None,
    "html_report": None,
    "exit_code": None,
    "execution_summary": None,
}
LOGS = deque(maxlen=2000)
LOG_SEQ = 0
RESULT_VALUE_HEADERS = {
    "期望值": ("期望值", "期望结果"),
    "实际值": ("实际值", "实际结果"),
    "偏差": ("偏差", "实际值与期望值的偏差"),
}
RESULT_CASE_HEADERS = ("编号", "用例编号", "用例号", "用例", "case", "case_no", "id")
RESULT_ACTUAL_STATUS_HEADERS = ("实际状态", "实际运行状态")

# 每个字段的 index 指向 read_script/save_script 返回的七个数据单元格：
# 0=运行目录, 1=action, 2=object, 3..6=参数 1..4。
# 内置关键词定义在 keywords/keyword_store.py，项目自定义关键词追加在其后。
KEYWORDS = BUILTIN_KEYWORDS

HEADERS = ["编号", "运行目录", "action", "object", "参数1", "参数2", "参数3", "参数4"]

ALLOWED_AI_ORIGINS = frozenset({
    "http://127.0.0.1:18081",
    "http://localhost:18081",
    "tauri://localhost",
    "http://tauri.localhost",
    "https://tauri.localhost",
})


class BufferLogHandler(logging.Handler):
    def emit(self, record):
        global LOG_SEQ
        LOG_SEQ += 1
        LOGS.append({
            "seq": LOG_SEQ,
            "text": self.format(record),
            "project_id": RUN_LOG_PROJECT,
        })


def _rel(p, base=None):
    p = Path(p).resolve()
    try:
        return str(p.relative_to((base or ROOT).resolve())) or "."
    except ValueError:
        return str(p)


def _current_user() -> User | None:
    return CURRENT_USER.get()


def _project_role(project: Project) -> str | None:
    user = _current_user()
    if user is None:
        return None
    if user.is_admin:
        return "owner"
    assert AUTH is not None
    return AUTH.project_role(project.id, user.id)


def _require_project_role(project: Project, minimum: str = "viewer") -> str:
    if not MULTIUSER:
        return "owner"
    user = _current_user()
    if user is None:
        raise AuthError("请先登录", 401, "unauthorized")
    if user.is_admin:
        return "owner"
    assert AUTH is not None
    role = AUTH.project_role(project.id, user.id)
    order = {"viewer": 0, "editor": 1, "owner": 2}
    if role is None or order.get(role, -1) < order.get(minimum, 0):
        raise AuthError(
            "当前账号没有该项目的访问权限",
            403,
            "project_forbidden",
        )
    return role


def _require_admin() -> User:
    user = _current_user()
    if not MULTIUSER:
        raise AuthError("该接口仅在多用户模式下可用", 400, "multiuser_required")
    if user is None:
        raise AuthError("请先登录", 401, "unauthorized")
    if not user.is_admin:
        raise AuthError("需要管理员权限", 403, "admin_required")
    return user


def _visible_projects(user: User | None = None) -> list[Project]:
    projects = STORE.projects()
    if not MULTIUSER:
        return projects
    user = user or _current_user()
    if user is None:
        return []
    if user.is_admin:
        return projects
    assert AUTH is not None
    allowed = AUTH.accessible_project_ids(user.id)
    return [project for project in projects if project.id in allowed]


def _project_for_user(user: User | None = None) -> Project:
    if not MULTIUSER:
        return STORE.active()
    user = user or _current_user()
    if user is None:
        raise AuthError("请先登录", 401, "unauthorized")
    assert AUTH is not None
    active_id = AUTH.get_active_project(user.id)
    if active_id:
        try:
            project = STORE.get(active_id)
        except ProjectError:
            project = None
        if project is not None and (
            user.is_admin or AUTH.project_role(project.id, user.id)
        ):
            return project
    visible = _visible_projects(user)
    if visible:
        return visible[0]
    if user.is_admin:
        return STORE.active()
    raise AuthError(
        "当前账号尚未加入任何项目，请联系管理员分配项目权限",
        403,
        "no_project",
    )


def _active_scope():
    project = _project_for_user()
    _require_project_role(project, "viewer")
    config_path = (
        CONFIG_PATH if project.legacy else project.root / "config.yaml"
    ).resolve()
    return project, project.root.resolve(), config_path


def _project_config_path(project: Project) -> Path:
    return CONFIG_PATH if project.legacy else project.root / "config.yaml"


def _resolve_member(project: Project, value, fallback=None) -> Path:
    raw = value if value not in (None, "") else fallback
    if raw in (None, ""):
        raise ProjectError("文件路径不能为空")
    if project.legacy:
        return resolve_path(raw, project.root)
    return STORE.resolve_member(project, raw)


def resolve_report_file(project: Project, value) -> Path:
    raw = str(value or "").strip()
    if not raw:
        raise ProjectError("报告路径不能为空")
    root = project.root.resolve()
    path = Path(raw)
    candidates = []
    if path.is_absolute():
        candidates.append(path)
    else:
        candidates.append(root / raw)
        directory = str(STATE.get("report_directory") or "").strip()
        if directory:
            candidates.append(Path(directory) / raw)
        candidates.append(root / "exports" / "reports" / raw)
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            continue
        if resolved.is_file():
            return resolved
    raise ProjectError("报告文件不存在")


def _project_rel(project: Project, value) -> str:
    return _rel(value, project.root)


def _query_int(value, default, minimum, maximum):
    try:
        parsed = int(value or default)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(parsed, maximum))


def project_relative_path(path, require_input=False, project=None) -> dict:
    project = project or STORE.active()
    candidate = _resolve_member(project, path)
    try:
        relative_path = candidate.relative_to(project.root.resolve()).as_posix()
    except ValueError as exc:
        raise ProjectError("路径必须位于当前项目内") from exc
    if not candidate.is_file():
        raise ProjectError(f"文件不存在: {path}")
    inputs_root = (project.root / "inputs").resolve()
    try:
        input_path = candidate.relative_to(inputs_root).as_posix()
    except ValueError:
        input_path = ""
    if require_input and not input_path:
        raise ProjectError("主输入卡必须选择当前项目 inputs 目录中的文件")
    return {
        "ok": True,
        "path": relative_path,
        "input_path": input_path,
    }


def _resolve_ai_input_path(project: Project, value) -> Path:
    candidate = _resolve_member(project, value)
    project_root = project.root.resolve()
    inputs_root = (project_root / "inputs").resolve()
    try:
        candidate = candidate.resolve()
        candidate.relative_to(inputs_root)
    except ValueError as exc:
        raise AIAgentError(
            "AI 只能修改当前项目 inputs 目录中的输入卡",
            code="input_path_required",
        ) from exc
    if not candidate.is_file():
        raise AIAgentError(
            f"输入卡不存在: {_project_rel(project, candidate)}",
            code="input_not_found",
        )
    return candidate


def _project_payload(project: Project) -> dict:
    payload = project.to_dict(STORE.software_library)
    if MULTIUSER:
        payload["project_role"] = _project_role(project)
    return payload


def _projects_payload() -> dict:
    user = _current_user()
    try:
        active = _project_for_user(user)
    except AuthError:
        active = None
    projects = _visible_projects(user)
    if active is not None:
        if active.id != LEGACY_PROJECT_ID and not any(
            project.id == active.id for project in projects
        ):
            projects.insert(0, active)
    return {
        "current": _project_payload(active) if active is not None else None,
        "projects": [
            {
                **_project_payload(project),
                "current": active is not None and project.id == active.id,
            }
            for project in projects
        ],
        "projects_root": _rel(STORE.projects_root),
    }


def _software_payload() -> dict:
    SOFTWARE_LIBRARY.ensure_root()
    return {
        "software": software_catalog(SOFTWARE_LIBRARY),
        "library_root": _rel(SOFTWARE_LIBRARY.root),
        "library_root_absolute": str(SOFTWARE_LIBRARY.root),
    }


def _reset_run_state(project: Project) -> None:
    if STATE["running"]:
        raise ProjectError("任务运行期间不能切换或删除项目")
    STATE["order"] = []
    STATE["steps"] = {}
    STATE["summary"] = None
    STATE["project_id"] = project.id
    STATE["run_id"] = None
    STATE["reports"] = None
    STATE["report_directory"] = None
    STATE["html_report"] = None
    STATE["exit_code"] = None
    STATE["execution_summary"] = None


def _assert_project_management_available(
    action: str, project: Project | None = None
) -> None:
    if project is not None:
        if STATE["running"] and STATE["project_id"] == project.id:
            raise ProjectError(f"任务运行期间不能{action}该项目")
        return
    if STATE["running"] and not MULTIUSER:
        raise ProjectError(f"任务运行期间不能{action}项目")


def _remember_run_state() -> None:
    project_id = str(STATE.get("project_id") or "")
    if not project_id:
        return
    snapshot = dict(STATE)
    snapshot["order"] = list(STATE.get("order") or [])
    snapshot["steps"] = {
        key: dict(value)
        for key, value in (STATE.get("steps") or {}).items()
    }
    with RUN_HISTORY_LOCK:
        RUN_HISTORY[project_id] = snapshot


def _status_fields(source: dict, project_id: str) -> dict:
    return {
        "running": bool(source.get("running")),
        "order": source.get("order") or [],
        "steps": source.get("steps") or {},
        "summary": source.get("summary"),
        "project_id": project_id,
        "run_id": source.get("run_id"),
        "reports": source.get("reports"),
        "report_directory": source.get("report_directory"),
        "html_report": source.get("html_report"),
        "exit_code": source.get("exit_code"),
        "execution_summary": source.get("execution_summary"),
    }


def _run_status(project: Project) -> dict:
    if STATE.get("project_id") == project.id:
        return _status_fields(STATE, project.id)
    with RUN_HISTORY_LOCK:
        snapshot = RUN_HISTORY.get(project.id)
    if snapshot is not None:
        return _status_fields(snapshot, project.id)
    return {
        "running": False,
        "order": [],
        "steps": {},
        "summary": None,
        "project_id": project.id,
        "run_id": None,
        "reports": None,
        "report_directory": None,
        "html_report": None,
        "exit_code": None,
        "execution_summary": None,
    }


class RevisionConflict(ProjectError):
    def __init__(self, current: int):
        super().__init__("项目内容已被其他用户修改，请刷新后再保存")
        self.current = int(current)


def _check_revision(project: Project, data: dict) -> None:
    raw = data.get("base_revision")
    if raw is None or raw == "":
        return
    try:
        base = int(raw)
    except (TypeError, ValueError) as exc:
        raise ProjectError("base_revision 必须是整数") from exc
    current = int(STORE.get(project.id).revision or 1)
    if base != current:
        raise RevisionConflict(current)


def _batch_write_mode(data: dict) -> str:
    raw = str(data.get("mode") or "").strip().lower()
    if raw:
        if raw not in {"new", "overwrite", "append"}:
            raise ProjectError("批量建剧写入方式必须是 new / overwrite / append")
        return raw
    return "overwrite" if data.get("overwrite") else "new"


def _batch_script_targets(
    project: Project,
    primary: Any,
    case_count: int,
    batch_size: int,
    mode: str,
) -> list[Path]:
    """解析分批后的剧本路径，并拒绝追加模式下的拆分。"""
    try:
        paths = batch_script_paths(primary, case_count, batch_size)
    except ScriptWizardError as exc:
        raise ProjectError(str(exc)) from exc
    if mode == "append" and len(paths) > 1:
        raise ProjectError(
            "追加模式不支持自动分批；请将每批用例数设为 0，"
            "或改用新建/覆盖模式"
        )
    targets: list[Path] = []
    seen: set[Path] = set()
    for path in paths:
        target = _resolve_member(project, path)
        if target.suffix.lower() != ".xlsx":
            raise ProjectError("批量建剧的剧本文件必须使用 .xlsx 扩展名")
        if target in seen:
            raise ProjectError(f"分批剧本路径重复: {_project_rel(project, target)}")
        seen.add(target)
        targets.append(target)
    return targets


def _unique_backup_path(script_path: Path) -> Path:
    backup = script_path.with_name(
        f"{script_path.name}.bak-{datetime.now():%Y%m%d-%H%M%S}"
    )
    index = 2
    while backup.exists():
        backup = script_path.with_name(
            f"{script_path.name}.bak-{datetime.now():%Y%m%d-%H%M%S}-{index}"
        )
        index += 1
    return backup


def _project_write_lock(project_id: str) -> threading.RLock:
    with PROJECT_LOCKS_LOCK:
        return PROJECT_LOCKS.setdefault(project_id, threading.RLock())


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def _atomic_save_workbook(workbook: Workbook, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(
        f".{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp{path.suffix}"
    )
    workbook.save(temporary)
    os.replace(temporary, path)


def _atomic_copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(
        f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    shutil.copy2(source, temporary)
    os.replace(temporary, target)


def _bump_project_revision(project: Project) -> int:
    return STORE.bump_revision(project.id)


def _load_cases(script):
    commands = read_table_safe(script)
    totals = {}
    order = []
    for cmd in commands:
        case_no = str(cmd[0])
        if case_no not in totals:
            totals[case_no] = 0
            order.append(case_no)
        totals[case_no] += 1
    return order, totals


def read_table_safe(script):
    from common.util_prisma import read_table
    return read_table(script)



# ---------- Input-deck parsing helpers ----------


def _parse_generic_input(path, input_format="", display_root=None):
    p = resolve_path(path)
    if not p or not p.is_file():
        return {"error": f"输入卡不存在: {path}"}
    return parse_generic_input_file(
        p, display_path=_rel(p, display_root), input_format=input_format or None
    )


def search_generic_input_file(
    path, query="", limit=200, search_all=True, input_format="", display_root=None
):
    p = resolve_path(path)
    if not p or not p.is_file():
        return {"ok": False, "error": f"输入卡不存在: {path}"}
    return _search_input_file(
        p,
        query,
        limit,
        search_all=search_all,
        input_format=input_format or None,
        display_path=_rel(p, display_root),
    )

def parse_relap_input(path, display_root=None):
    """Parse a RELAP5 input deck while preserving every non-empty line."""
    p = resolve_path(path)
    if not p or not p.is_file():
        return {"error": f"输入卡不存在: {path}"}
    return parse_relap_input_file(p, display_path=_rel(p, display_root))


def search_relap_input_file(
    path, query="", limit=200, search_all=False, display_root=None
):
    """Search parsed card fields and return stable in-place edit targets."""
    p = resolve_path(path)
    if not p or not p.is_file():
        return {"ok": False, "error": f"输入卡不存在: {path}"}
    parsed = parse_relap_input_file(p, display_path=_rel(p, display_root))
    if parsed.get("error"):
        return {"ok": False, "error": parsed["error"]}
    terms = [part.lower() for part in str(query or "").strip().split() if part]
    max_results = max(1, min(int(limit or 200), 1000))
    results = []
    for entry in parsed.get("entries", []):
        if entry.get("kind") != "card" or not entry.get("effective"):
            continue
        fields = entry.get("fields") or []
        haystack = " ".join([str(entry.get("line_no", "")), str(entry.get("card_id") or ""), str(entry.get("keyword") or ""), str(entry.get("raw") or ""), *fields]).lower()
        if terms and not all(term in haystack for term in terms):
            continue
        token_indexes = range(len(fields)) if search_all else ([0] if fields else [])
        for index in token_indexes:
            value = fields[index]
            target_keyword = entry.get("target_keyword") or entry.get("keyword") or "-"
            results.append({
                "target": f"{entry.get('card_id')}:{target_keyword}:{index + 1}@{entry.get('line_no')}",
                "line_no": entry.get("line_no"), "card_id": entry.get("card_id"),
                "field_line_no": (
                    (entry.get("field_line_nos") or [])[index]
                    if index < len(entry.get("field_line_nos") or [])
                    else entry.get("line_no")
                ),
                "keyword": entry.get("keyword"), "target_keyword": target_keyword,
                "field": index + 1, "value": value,
                "raw": entry.get("raw", ""), "format": entry.get("format", ""),
                "category": entry.get("category", ""), "path": _rel(p, display_root),
                "field_count": len(fields), "fields": fields,
            })
            if len(results) >= max_results:
                return {"ok": True, "path": _rel(p, display_root), "filename": p.name, "count": len(results), "results": results, "summary": parsed.get("summary") or {}}
    return {"ok": True, "path": _rel(p, display_root), "filename": p.name, "count": len(results), "results": results, "summary": parsed.get("summary") or {}}



def parse_relap_output(path, max_lines=2000, display_root=None):
    """Parse RELAP5 output text into sections and key lines."""
    p = resolve_path(path)
    if not p or not p.is_file():
        return {"error": f"输出文件不存在: {path}"}
    sections = {
        "input_listing": False,
        "processing_info": False,
        "input_success": False,
        "major_edit_count": 0,
        "hydrodynamic_edit": False,
        "heat_structure_edit": False,
        "errors": [],
    }
    lines_out = []
    for i, raw in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        line = raw.rstrip("\n")
        if len(lines_out) < max_lines:
            lines_out.append(line)
        s = line.strip()
        if not s:
            continue
        lower = s.lower()
        if "listing of input data" in lower:
            sections["input_listing"] = True
        if "input processing completed successfully" in lower:
            sections["input_success"] = True
        if "major edit" in lower:
            sections["major_edit_count"] += 1
        if "edit of hydrodynamic components after input processing" in lower:
            sections["hydrodynamic_edit"] = True
        if "edit of heat structures after input processing" in lower:
            sections["heat_structure_edit"] = True
        if "error" in lower or "fatal" in lower or "severe (" in lower:
            sections["errors"].append(line)
        elif re.match(r"^\s*\d*\*{6,}\s*\S", s) and "Input processing completed" not in s:
            sections["errors"].append(line)
    summary = {
        "path": _rel(p, display_root),
        "has_input_listing": sections["input_listing"],
        "input_success": sections["input_success"],
        "major_edit_count": sections["major_edit_count"],
        "has_hydrodynamic_edit": sections["hydrodynamic_edit"],
        "has_heat_structure_edit": sections["heat_structure_edit"],
        "error_count": len(sections["errors"]),
    }
    return {"summary": summary, "errors": sections["errors"], "lines": lines_out}

# ---------- script editor ----------

def read_script(path, display_root=None):
    p = resolve_path(path)
    if not p.is_file():
        return {"error": f"文件不存在: {p}"}
    wb = load_workbook(p, data_only=True)
    name = next((n for n in wb.sheetnames if n.lower() == "testcase"), None)
    if not name:
        wb.close()
        return {"error": "缺少名为 testcase 的 sheet"}
    ws = wb[name]
    cases = []
    cur = None
    for row in ws.iter_rows(min_row=2):
        values = [c.value for c in row]
        if not any(v is not None and str(v).strip() != "" for v in values):
            continue
        no = "" if values[0] is None else str(values[0]).strip()
        cells = []
        for v in values[1:9]:
            cells.append("" if v is None else str(v).strip())
        while len(cells) < 7:
            cells.append("")
        if no or cur is None:
            cur = {"no": no, "rows": []}
            cases.append(cur)
        cur["rows"].append(cells[:7])
    wb.close()
    return {"path": _rel(p, display_root), "cases": cases}


def save_script(path, cases, display_root=None):
    p = resolve_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "testcase"
    ws.append(HEADERS)
    r = 2
    for case in cases:
        start = r
        rows = case.get("rows") or []
        if not rows:
            continue
        for row in rows:
            ws.cell(r, 1, case.get("no", "") if r == start else None)
            for i in range(7):
                v = row[i] if i < len(row) else ""
                ws.cell(r, i + 2, "" if v is None else str(v))
            r += 1
        if r - 1 > start:
            ws.merge_cells(start_row=start, start_column=1, end_row=r - 1, end_column=1)
    _atomic_save_workbook(wb, p)
    wb.close()
    return {"ok": True, "path": _rel(p, display_root)}


def read_results(path, display_root=None):
    p = resolve_path(path)
    if not p.is_file():
        return {"error": f"文件不存在: {p}"}
    wb = load_workbook(p, data_only=True, read_only=True)
    ws = wb.active
    rows = [[("" if c.value is None else str(c.value)) for c in row] for row in ws.iter_rows()]
    wb.close()
    if not rows:
        rows = [["期望值", "实际值"]]
    else:
        header = [str(value).strip() for value in rows[0]]
        while header and not header[-1]:
            header.pop()
        for row in rows[1:]:
            del row[len(header):]
        for canonical, aliases in RESULT_VALUE_HEADERS.items():
            index = next(
                (i for i, value in enumerate(header) if value in aliases),
                None,
            )
            if index is not None:
                header[index] = canonical
                continue
            insert_at = len(header)
            if "结论" in header:
                insert_at = header.index("结论")
            header.insert(insert_at, canonical)
            for row in rows[1:]:
                row.insert(insert_at, "")
        rows[0] = header
    return {"path": _rel(p, display_root), "rows": rows}


def filter_results_by_script(rows, case_order):
    """Align result rows to the current script and mark empty rows as unexecuted."""
    if not rows:
        rows = [["期望值", "实际值"]]
    if not case_order:
        return rows

    header = list(rows[0])
    case_headers = {name.lower() for name in RESULT_CASE_HEADERS}
    case_col = next(
        (
            index
            for index, value in enumerate(header)
            if str(value).strip().lower() in case_headers
        ),
        None,
    )
    if case_col is None:
        return rows

    rows_by_case = {}
    for row in rows[1:]:
        values = list(row) + [""] * max(0, len(header) - len(row))
        case_no = str(values[case_col]).strip()
        if case_no and case_no not in rows_by_case:
            rows_by_case[case_no] = values[:len(header)]

    result_headers = {
        alias
        for canonical, aliases in RESULT_VALUE_HEADERS.items()
        for alias in (canonical, *aliases)
    } | set(RESULT_ACTUAL_STATUS_HEADERS)
    result_columns = [
        index
        for index, value in enumerate(header)
        if str(value).strip() in result_headers
    ]
    conclusion_col = next(
        (
            index
            for index, value in enumerate(header)
            if str(value).strip() == "结论"
        ),
        None,
    )

    aligned = [header]
    for raw_case_no in case_order:
        case_no = str(raw_case_no or "").strip()
        if not case_no:
            continue
        row = rows_by_case.get(case_no)
        if row is None:
            row = [""] * len(header)
            row[case_col] = case_no
            if conclusion_col is not None:
                row[conclusion_col] = "未执行"
            aligned.append(row)
            continue

        has_result = any(
            index < len(row) and str(row[index]).strip()
            for index in result_columns
        )
        conclusion = (
            str(row[conclusion_col]).strip()
            if conclusion_col is not None and conclusion_col < len(row)
            else ""
        )
        if (
            not has_result
            and conclusion_col is not None
            and conclusion in {"", "通过", "待比对"}
        ):
            row[conclusion_col] = "未执行"
        aligned.append(row)
    return aligned


def list_files(rel_path, boundary=None):
    boundary = Path(boundary or ROOT).resolve()
    base = resolve_path(rel_path or ".", boundary)
    try:
        base.relative_to(boundary)
    except ValueError as exc:
        raise ProjectError("目录必须位于当前项目内") from exc
    if not base.is_dir():
        return {"error": f"目录不存在: {base}"}
    entries = []
    try:
        for item in sorted(base.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            if item.name.startswith("."):
                continue
            size = item.stat().st_size if item.is_file() else None
            entries.append({"name": item.name, "dir": item.is_dir(), "size": size})
    except PermissionError:
        return {"error": "无权限访问该目录"}
    return {"path": _rel(base, boundary),
            "parent": _rel(base.parent, boundary) if base != boundary else None,
            "entries": entries}


MAX_UPLOAD_BYTES = 1024 * 1024 * 1024


def _server_scope_root(project: Project, scope) -> Path:
    value = str(scope or "project").strip().lower()
    if value == "software":
        if MULTIUSER:
            _require_admin()
        SOFTWARE_LIBRARY.ensure_root()
        return SOFTWARE_LIBRARY.root.resolve()
    if value == "home":
        if MULTIUSER:
            _require_admin()
        return Path.home().resolve()
    if value not in ("", "project"):
        raise ProjectError("未知的服务器浏览范围")
    return project.root.resolve()


def browse_server_directory(project: Project, scope, value) -> dict:
    root = _server_scope_root(project, scope)
    raw = str(value or "").strip()
    base = Path(os.path.expanduser(raw)) if raw else root
    if not base.is_absolute():
        base = root / base
    base = base.resolve()
    try:
        base.relative_to(root)
    except ValueError as exc:
        raise ProjectError("只能浏览允许的服务器目录") from exc
    if not base.is_dir():
        raise ProjectError(f"目录不存在: {base}")
    entries = []
    try:
        items = sorted(
            base.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower())
        )
    except PermissionError as exc:
        raise ProjectError("无权限读取该目录") from exc
    for item in items:
        if item.name.startswith("."):
            continue
        try:
            resolved = item.resolve()
            resolved.relative_to(root)
            is_dir = resolved.is_dir()
            size = resolved.stat().st_size if resolved.is_file() else None
        except (OSError, ValueError):
            continue
        entries.append({
            "name": item.name,
            "dir": is_dir,
            "size": size,
            "abs": str(resolved),
        })
    return {
        "ok": True,
        "scope": str(scope or "project"),
        "root": str(root),
        "path": str(base),
        "parent": None if base == root else str(base.parent),
        "entries": entries,
    }


def save_uploaded_file(
    project: Project,
    scope,
    rel_dir,
    name,
    length,
    reader,
    overwrite: bool = False,
) -> dict:
    root = _server_scope_root(project, scope)
    raw_dir = str(rel_dir or ".").strip() or "."
    base = Path(os.path.expanduser(raw_dir))
    if not base.is_absolute():
        base = root / base
    base = base.resolve()
    try:
        base.relative_to(root)
    except ValueError as exc:
        raise ProjectError("上传目录必须位于允许的服务器目录内") from exc
    if not base.is_dir():
        raise ProjectError(f"上传目录不存在: {base}")
    clean = Path(str(name or "").replace("\\", "/")).name.strip()
    if not clean or clean in (".", "..") or clean.startswith("."):
        raise ProjectError("文件名无效")
    target = (base / clean).resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise ProjectError("文件名无效") from exc
    if target.exists() and target.is_dir():
        raise ProjectError("同名目录已存在，不能覆盖")
    if target.exists() and not overwrite:
        return {"exists": True, "name": clean, "absolute_path": str(target)}
    if target.is_symlink():
        target.unlink()
    written = 0
    try:
        with target.open("wb") as out:
            remaining = int(length)
            while remaining > 0:
                chunk = reader(min(1024 * 1024, remaining))
                if not chunk:
                    raise ProjectError("上传数据不完整，请重试")
                out.write(chunk)
                written += len(chunk)
                remaining -= len(chunk)
    except Exception:
        try:
            target.unlink()
        except OSError:
            pass
        raise
    try:
        relative = target.relative_to(project.root.resolve()).as_posix()
    except ValueError:
        relative = str(target)
    return {
        "exists": False,
        "name": clean,
        "path": relative,
        "absolute_path": str(target),
        "size": written,
    }


def read_logfile(lines=300, project=None):
    project = project or STORE.active()
    p = project.root / "log" / "prisma_run.log"
    if not p.is_file():
        return {"text": ""}
    data = p.read_text(encoding="utf-8", errors="replace").splitlines()
    return {"text": "\n".join(data[-int(lines):])}


def clear_logfile(project=None):
    global LOG_SEQ
    project = project or STORE.active()
    path = project.root / "log" / "prisma_run.log"
    with LOCK:
        release_log_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
        init_log(path.parent)
        LOGS.clear()
        LOG_SEQ = 0
    return {"ok": True, "text": ""}


# ---------- run control ----------

def start_run(script, check, exe, mode, workers):
    global RUN_LOG_PROJECT
    with LOCK:
        if STATE["running"]:
            owner = STATE.get("project_id")
            owner_name = ""
            if owner:
                try:
                    owner_name = STORE.get(str(owner)).name
                except ProjectError:
                    owner_name = str(owner)
            suffix = f"（{owner_name}）" if owner_name else ""
            return False, f"服务器已有任务在运行{suffix}，请等待完成后再试"
        project, root, config_path = _active_scope()
        script_path = _resolve_member(project, script)
        check_path = _resolve_member(project, check)
        if not script_path.is_file():
            return False, f"测试剧本不存在: {_project_rel(project, script_path)}"
        if not check_path.is_file():
            return False, f"结果表不存在: {_project_rel(project, check_path)}"
        if exe:
            exe_path = Path(exe)
            if exe_path.is_file():
                inputs_dir = root / "inputs"
                inputs_dir.mkdir(parents=True, exist_ok=True)
                target = STORE.resolve_member(
                    project, inputs_dir / exe_path.name
                ) if not project.legacy else inputs_dir / exe_path.name
                if not target.exists():
                    shutil.copy2(exe_path, target)

        cfg = read_config(config_path)
        cfg["dataConfigPath"] = _project_rel(project, script_path)
        cfg["checkConfigPath"] = _project_rel(project, check_path)
        cfg["runMode"] = str(mode or "simulate")
        cfg["maxWorkers"] = int(workers or 0)
        if exe and Path(exe).is_file():
            cfg["executableName"] = Path(exe).name
        _atomic_write_text(
            config_path,
            yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False),
        )

        order, totals = _load_cases(script_path)
        RUN_LOG_PROJECT = project.id
        STATE["running"] = True
        STATE["stop_event"].clear()
        STATE["order"] = order
        STATE["steps"] = {c: {"index": 0, "total": totals[c], "ok": True, "done": False}
                          for c in order}
        STATE["summary"] = None
        STATE["project_id"] = project.id
        STATE["run_id"] = None
        STATE["reports"] = None
        STATE["report_directory"] = None
        STATE["html_report"] = None
        STATE["exit_code"] = None
        STATE["execution_summary"] = None
        init_log(root / "log")

    def progress(case_no, index, total, ok):
        step = STATE["steps"].get(case_no)
        if step is not None:
            step["index"] = index
            step["total"] = total
            step["ok"] = bool(ok)
            step["done"] = (not ok) or index >= total

    def worker():
        global RUN_LOG_PROJECT
        started_at = utc_now()
        try:
            summary = execute_testcase(
                file_path=str(script_path), max_workers=int(workers or 0),
                stop_event=STATE["stop_event"], progress_cb=progress,
                project_root=root,
                config_path=config_path,
                return_summary=True,
            )
        except Exception as exc:
            logging.getLogger("prisma").exception("run failed: %s", exc)
            finished_at = utc_now()
            summary = ExecutionSummary(
                results={},
                outcomes={},
                run_id=f"api-error-{finished_at}",
                started_at=started_at,
                finished_at=finished_at,
                fatal_error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            reports = summary.reports.to_dict() if summary.reports else None
            STATE["summary"] = dict(summary.results)
            STATE["run_id"] = summary.run_id
            STATE["reports"] = reports
            STATE["report_directory"] = (
                reports.get("directory") if reports else None
            )
            STATE["html_report"] = reports.get("html") if reports else None
            STATE["exit_code"] = summary.exit_code
            STATE["execution_summary"] = summary.to_dict()
            STATE["running"] = False
            _remember_run_state()
            RUN_LOG_PROJECT = None

    threading.Thread(target=worker, daemon=True).start()
    return True, "started"


class Handler(BaseHTTPRequestHandler):
    def _request_path(self):
        return urlparse(self.path).path

    def _is_ai_request(self):
        return self._request_path().startswith("/api/ai/")

    def _request_origin(self):
        headers = getattr(self, "headers", None)
        return str(headers.get("Origin") or "").strip() if headers else ""

    def _ai_origin_allowed(self):
        origin = self._request_origin()
        if not origin:
            return True
        if origin in ALLOWED_AI_ORIGINS or origin in ALLOWED_ORIGINS:
            return True
        headers = getattr(self, "headers", None)
        host = str(headers.get("Host") or "").strip() if headers else ""
        return bool(host and urlparse(origin).netloc == host)

    def _assert_ai_origin(self):
        if not self._is_ai_request() or self._ai_origin_allowed():
            return True
        self._send({
            "ok": False,
            "error": "请求来源不受信任",
            "code": "origin_not_allowed",
        }, 403)
        return False

    def _send(self, payload, status=200, headers: list[tuple[str, str]] | None = None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        origin = self._request_origin()
        request_headers = getattr(self, "headers", None)
        host_value = request_headers.get("Host") if request_headers else ""
        host = str(host_value or "").strip()
        same_origin = bool(origin and host and urlparse(origin).netloc == host)
        if origin and (
            origin in ALLOWED_AI_ORIGINS
            or origin in ALLOWED_ORIGINS
            or (MULTIUSER and same_origin)
        ):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")
        elif not MULTIUSER and not self._is_ai_request():
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers", "Content-Type, Authorization"
        )
        for name, value in headers or []:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        status: int = 200,
        cache: str = "no-store",
        frame_options: str = "DENY",
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", frame_options)
        self.end_headers()
        self.wfile.write(body)

    def _send_download_file(self, target: Path) -> None:
        stream = None
        if target.is_dir():
            stream = tempfile.TemporaryFile()
            with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
                for item in sorted(target.rglob("*")):
                    if not item.is_file() or item.is_symlink():
                        continue
                    try:
                        archive.write(
                            item,
                            (Path(target.name) / item.relative_to(target)).as_posix(),
                        )
                    except OSError:
                        continue
            size = stream.tell()
            stream.seek(0)
            filename = target.name + ".zip"
            content_type = "application/zip"
        else:
            size = target.stat().st_size
            stream = target.open("rb")
            filename = target.name
            content_type = (
                mimetypes.guess_type(filename)[0] or "application/octet-stream"
            )
        ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename) or "download"
        disposition = (
            'attachment; filename="{}"; filename*=UTF-8\'\'{}'
        ).format(ascii_name, quote(filename, safe=""))
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", disposition)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            shutil.copyfileobj(stream, self.wfile, 1024 * 256)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            stream.close()

    def _send_report_file(self, target: Path) -> None:
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "sandbox allow-scripts allow-popups allow-downloads allow-forms",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _redirect(
        self,
        location: str,
        status: int = 302,
        headers: list[tuple[str, str]] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        for name, value in headers or []:
            self.send_header(name, value)
        self.end_headers()

    def _request_token(self) -> tuple[str, bool]:
        authorization = str(self.headers.get("Authorization") or "").strip()
        if authorization.lower().startswith("bearer "):
            return authorization[7:].strip(), False
        cookie = SimpleCookie()
        try:
            cookie.load(str(self.headers.get("Cookie") or ""))
        except Exception:
            return "", True
        morsel = cookie.get(SESSION_COOKIE)
        return (morsel.value if morsel else ""), True

    def _authenticate_request(self) -> bool:
        CURRENT_USER.set(None)
        if not MULTIUSER:
            return True
        path = self._request_path()
        token, from_cookie = self._request_token()
        user = AUTH.resolve_session(token) if (AUTH and token) else None
        if user is not None:
            CURRENT_USER.set(user)
        public = {
            "/login",
            "/api/auth/login",
            "/api/auth/logout",
            "/api/auth/health",
        }
        if path in public:
            return True
        if user is None:
            if path.startswith("/api/"):
                self._send({
                    "ok": False,
                    "error": "未登录或登录已过期",
                    "code": "unauthorized",
                }, 401)
            else:
                target = "/login"
                if path not in ("/", "/index.html"):
                    target += "?next=" + quote(path, safe="")
                self._redirect(target)
            return False
        if self.command == "POST" and from_cookie:
            origin = self._request_origin()
            if not origin:
                request_headers = getattr(self, "headers", None)
                referer = (
                    request_headers.get("Referer")
                    if request_headers
                    else ""
                )
                origin = str(referer or "").strip()
            request_headers = getattr(self, "headers", None)
            host = str(
                (request_headers.get("Host") if request_headers else "")
                or ""
            ).strip()
            if origin and host and urlparse(origin).netloc != host:
                self._send({
                    "ok": False,
                    "error": "跨站请求已被拒绝",
                    "code": "cross_origin_rejected",
                }, 403)
                return False
        return True

    def _serve_ui(self, path: str) -> None:
        if path in ("/", "/index.html"):
            target = UI_ROOT / "index.html"
        elif path == "/login":
            target = UI_ROOT / "login.html"
        elif path == "/admin":
            if MULTIUSER:
                user = _current_user()
                if user is None or not user.is_admin:
                    self._redirect("/")
                    return
            target = UI_ROOT / "admin.html"
        elif path == "/favicon.ico":
            target = UI_ROOT / "plot" / "favicon.svg"
        elif path.startswith("/plot/"):
            target = UI_ROOT / path.lstrip("/")
        else:
            self._send({"error": "not found"}, 404)
            return
        try:
            resolved = target.resolve()
            resolved.relative_to(UI_ROOT.resolve())
        except (ValueError, OSError):
            self._send({"error": "not found"}, 404)
            return
        if not resolved.is_file():
            self._send({"error": "not found"}, 404)
            return
        content_type = mimetypes.guess_type(resolved.name)[0] or (
            "application/octet-stream"
        )
        if content_type.startswith("text/") or content_type in {
            "application/javascript",
            "application/json",
            "image/svg+xml",
        }:
            if content_type in {"application/javascript", "application/json"}:
                content_type += "; charset=utf-8"
            else:
                content_type += "; charset=utf-8"
        cache = (
            "no-store"
            if resolved.suffix.lower() in {".html", ".htm"}
            else "public, max-age=3600"
        )
        self._send_bytes(
            resolved.read_bytes(),
            content_type,
            cache=cache,
            frame_options=(
                "SAMEORIGIN" if path.startswith("/plot/") else "DENY"
            ),
        )

    def _login_key(self, username: str) -> str:
        client = str(self.client_address[0] if self.client_address else "")
        return f"{client}|{str(username or '').strip().casefold()}"

    def _login_blocked(self, key: str) -> bool:
        now = time.monotonic()
        with LOGIN_FAILURES_LOCK:
            attempts = LOGIN_FAILURES.get(key)
            if attempts is None:
                return False
            while attempts and now - attempts[0] > 300:
                attempts.popleft()
            if not attempts:
                LOGIN_FAILURES.pop(key, None)
                return False
            return len(attempts) >= 8

    def _record_login_failure(self, key: str) -> None:
        with LOGIN_FAILURES_LOCK:
            LOGIN_FAILURES.setdefault(key, deque()).append(time.monotonic())

    def _clear_login_failures(self, key: str) -> None:
        with LOGIN_FAILURES_LOCK:
            LOGIN_FAILURES.pop(key, None)

    def _session_cookie(self, token: str) -> tuple[str, str]:
        max_age = int(SESSION_HOURS * 3600)
        value = (
            f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; "
            f"Max-Age={max_age}"
        )
        if COOKIE_SECURE:
            value += "; Secure"
        return ("Set-Cookie", value)

    def _expired_cookie(self) -> tuple[str, str]:
        value = (
            f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
        )
        if COOKIE_SECURE:
            value += "; Secure"
        return ("Set-Cookie", value)

    def _require_active_editor(self) -> None:
        if not MULTIUSER:
            return
        project, _, _ = _active_scope()
        _require_project_role(project, "editor")

    def log_message(self, fmt, *args):
        pass

    def do_OPTIONS(self):
        if not self._assert_ai_origin():
            return
        self._send("ok")

    def do_GET(self):
        if not self._authenticate_request():
            return
        if not self._assert_ai_origin():
            return
        url = urlparse(self.path)
        if url.path == "/logout":
            token, _ = self._request_token()
            if token and AUTH is not None:
                AUTH.revoke_session(token)
            self._redirect("/login", headers=[self._expired_cookie()])
            return
        if not url.path.startswith("/api/"):
            self._serve_ui(url.path)
            return
        qs = parse_qs(url.query)
        q = lambda k: qs.get(k, [""])[0]
        try:
            if url.path == "/api/auth/health":
                self._send({
                    "ok": True,
                    "multiuser": MULTIUSER,
                    "server_time": utc_now(),
                })
                return
            elif url.path == "/api/auth/me":
                user = _current_user()
                self._send({
                    "ok": True,
                    "multiuser": MULTIUSER,
                    "user": user.to_dict() if user else None,
                })
                return
            elif url.path == "/api/admin/users":
                _require_admin()
                assert AUTH is not None
                self._send({
                    "ok": True,
                    "users": [user.to_dict() for user in AUTH.list_users()],
                })
                return
            elif url.path == "/api/admin/audit":
                _require_admin()
                assert AUTH is not None
                self._send({
                    "ok": True,
                    "entries": AUTH.recent_audit(
                        _query_int(q("limit"), 200, 1, 1000)
                    ),
                })
                return
            elif url.path == "/api/projects/members":
                if not MULTIUSER:
                    raise AuthError(
                        "该接口仅在多用户模式下可用", 400, "multiuser_required"
                    )
                project_id = q("project_id") or _project_for_user().id
                project = STORE.get(project_id)
                _require_project_role(project, "owner")
                assert AUTH is not None
                self._send({
                    "ok": True,
                    "project": _project_payload(project),
                    "members": AUTH.list_members(project.id),
                })
                return
            elif url.path == "/api/ai/settings":
                self._send({"ok": True, "settings": get_byok_public()})
                return
            if url.path == "/api/ai/connections":
                self._send(connection_store_public())
                return
            project, root, config_path = _active_scope()
            if url.path == "/api/config":
                cfg = read_config(config_path)
                executable_name = str(
                    cfg.get("executableName")
                    or getattr(
                        get_adapter(
                            str(cfg.get("softwareType") or "relap5"),
                            SOFTWARE_LIBRARY,
                        ),
                        "executable_name",
                        "",
                    )
                    or ""
                )
                exe = resolve_executable(
                    executable_name,
                    root / "test_cases",
                    str(cfg.get("softwareType") or "relap5"),
                    project_root=root,
                    library=SOFTWARE_LIBRARY,
                )
                self._send({"config": cfg, "exe": str(exe) if exe else ""})
            elif url.path == "/api/projects":
                self._send(_projects_payload())
            elif url.path == "/api/cases":
                script = q("script") or str(
                    read_config(config_path).get("dataConfigPath") or ""
                )
                self._send_script_cases(script, project)
            elif url.path == "/api/script":
                if not q("path"):
                    raise ProjectError("剧本路径不能为空")
                self._send(read_script(
                    _resolve_member(project, q("path")), project.root
                ))
            elif url.path == "/api/results":
                result_path = q("path") or str(
                    read_config(config_path).get("checkConfigPath") or ""
                )
                payload = read_results(
                    _resolve_member(project, result_path), project.root
                )
                script_path = q("script")
                if script_path and not payload.get("error"):
                    script_payload = read_script(
                        _resolve_member(project, script_path), project.root
                    )
                    if script_payload.get("error"):
                        raise ProjectError(
                            "按当前剧本过滤结果失败: " + script_payload["error"]
                        )
                    case_order = [
                        case.get("no")
                        for case in script_payload.get("cases") or []
                        if str(case.get("no") or "").strip()
                    ]
                    payload["rows"] = filter_results_by_script(
                        payload.get("rows") or [], case_order
                    )
                    payload["script"] = script_payload.get("path") or script_path
                    payload["case_count"] = len(case_order)
                    payload["filtered"] = bool(case_order)
                self._send(payload)
            elif url.path == "/api/reports":
                try:
                    self._send({"reports": discover_reports(project.root)})
                except VersionCompareError as exc:
                    raise ProjectError(str(exc)) from exc
            elif url.path == "/api/report/compare":
                try:
                    self._send(compare_reports(
                        project.root,
                        q("baseline"),
                        q("latest"),
                    ))
                except VersionCompareError as exc:
                    raise ProjectError(str(exc)) from exc
            elif url.path == "/api/keywords":
                self._send({
                    "keywords": all_keywords(project.root),
                    "software": software_catalog(SOFTWARE_LIBRARY),
                    "builtin_actions": list(IMPL_CHOICES),
                    "command_impl": COMMAND_IMPL,
                    "keyword_file": "keywords.json",
                })
            elif url.path == "/api/script/wizard":
                self._send(wizard_defaults(project, SOFTWARE_LIBRARY))
            elif url.path == "/api/software":
                self._send(_software_payload())
            elif url.path == "/api/files":
                self._send(list_files(q("path"), project.root))
            elif url.path == "/api/files/download":
                target = _resolve_member(project, q("path"))
                if not target.exists():
                    raise ProjectError(f"文件或目录不存在: {q('path')}")
                self._send_download_file(target)
                return
            elif url.path == "/api/report/view":
                target = resolve_report_file(project, q("path"))
                if target.suffix.lower() not in (".html", ".htm"):
                    raise ProjectError("只能在线查看 HTML 报告")
                self._send_report_file(target)
                return
            elif url.path == "/api/server/browse":
                self._send(browse_server_directory(
                    project, q("scope") or "project", q("path")
                ))
            elif url.path == "/api/logfile":
                self._send(read_logfile(q("lines") or 300, project))
            elif url.path == "/api/status":
                self._send(_run_status(project))
            elif url.path == "/api/input/formats":
                self._send({"formats": list(FORMAT_PROFILES.values())})
            elif url.path == "/api/ai/capabilities":
                self._send(ai_capabilities(project))
            elif url.path == "/api/ai/agent/capabilities":
                self._send(AgentRuntime(
                    project,
                    SOFTWARE_LIBRARY,
                ).capabilities())
            elif url.path == "/api/ai/agent/sessions":
                self._send(AgentRuntime(
                    project,
                    SOFTWARE_LIBRARY,
                ).list_sessions(
                    query=q("q"),
                    limit=_query_int(q("limit"), 20, 1, 100),
                ))
            elif url.path == "/api/ai/agent/status":
                self._send(AgentRuntime(
                    project,
                    SOFTWARE_LIBRARY,
                ).status(q("session_id")))
            elif url.path == "/api/ai/model-calls":
                ledger = OpenAICompatibleProvider(
                    load_ai_config()
                ).ledger_path
                self._send({
                    "ok": True,
                    "calls": query_model_calls(
                        ledger,
                        scenario=q("scenario"),
                        session_id=q("session_id"),
                        limit=_query_int(q("limit"), 100, 1, 1000),
                    ),
                })
            elif url.path == "/api/ai/model-usage":
                ledger = OpenAICompatibleProvider(
                    load_ai_config()
                ).ledger_path
                self._send(summarize_model_calls(
                    ledger,
                    scenario=q("scenario"),
                    session_id=q("session_id"),
                ))
            elif url.path == "/api/ai/agent/context":
                self._send(AgentRuntime(
                    project,
                    SOFTWARE_LIBRARY,
                ).context_snapshot(
                    q("session_id"),
                    q("snapshot_id"),
                ))
            elif url.path.startswith("/api/ai/agent/audit/"):
                session_id = url.path.rsplit("/", 1)[-1]
                self._send(AgentRuntime(
                    project,
                    SOFTWARE_LIBRARY,
                ).audit(session_id))
            elif url.path == "/api/ai/workflow/capabilities":
                self._send(workflow_capabilities(project, SOFTWARE_LIBRARY))
            elif url.path == "/api/ai/context/search":
                self._send({
                    "ok": True,
                    "references": search_references(
                        project.root,
                        q("q"),
                        int(q("limit") or 50),
                        q("category"),
                    ),
                })
            elif url.path == "/api/ai/context/categories":
                self._send({
                    "ok": True,
                    "categories": context_categories(),
                })
            elif url.path == "/api/ai/context/resolve":
                self._send(resolve_reference(q("ref"), project.root))
            elif url.path == "/api/ai/skills":
                self._send(list_skills(project))
            elif url.path.startswith("/api/ai/skills/export/"):
                self._send(export_skill(url.path.rsplit("/", 1)[-1]))
            elif url.path == "/api/ai/workflow/status":
                self._send(workflow_status(
                    project,
                    q("session_id"),
                    SOFTWARE_LIBRARY,
                ))
            elif url.path.startswith("/api/ai/workflow/audit/"):
                session_id = url.path.rsplit("/", 1)[-1]
                self._send(workflow_audit(
                    project,
                    session_id,
                    SOFTWARE_LIBRARY,
                ))
            elif url.path == "/api/ai/script/capabilities":
                self._send(script_capabilities(project, SOFTWARE_LIBRARY))
            elif url.path.startswith("/api/ai/script/audit/"):
                session_id = url.path.rsplit("/", 1)[-1]
                self._send(script_audit(
                    project, session_id, SOFTWARE_LIBRARY
                ))
            elif url.path.startswith("/api/ai/audit/"):
                session_id = url.path.rsplit("/", 1)[-1]
                self._send(ai_audit(project, session_id))
            elif url.path == "/api/input/search":
                self._send(search_generic_input_file(
                    _resolve_member(project, q("path")),
                    q("q"),
                    int(q("limit") or 200),
                    q("all") not in ("0", "false"),
                    q("format") or q("profile"),
                    display_root=project.root,
                ))
            elif url.path == "/api/input":
                self._send(_parse_generic_input(
                    _resolve_member(project, q("path")),
                    q("format") or q("profile"),
                    display_root=project.root,
                ))
            elif url.path == "/api/relap/input/search":
                self._send(search_relap_input_file(
                    _resolve_member(project, q("path")),
                    q("q"),
                    int(q("limit") or 200),
                    q("all") in ("1", "true"),
                    display_root=project.root,
                ))
            elif url.path == "/api/relap/input":
                self._send(parse_relap_input(
                    _resolve_member(project, q("path")), project.root
                ))
            elif url.path == "/api/relap/output":
                self._send(parse_relap_output(
                    _resolve_member(project, q("path")),
                    int(q("lines") or 2000),
                    project.root,
                ))
            elif url.path == "/api/logs":
                after = int(q("after") or 0)
                self._send({
                    "lines": [
                        line
                        for line in LOGS
                        if line["seq"] > after
                        and line.get("project_id") in (None, project.id)
                    ]
                })
            else:
                self._send({"error": "not found"}, 404)
        except AIAgentError as exc:
            self._send(exc.to_dict(), exc.status_code)
        except ContextReferenceError as exc:
            self._send(exc.to_dict(), exc.status_code)
        except BYOKError as exc:
            self._send(exc.to_dict(), exc.status_code)
        except ProviderError as exc:
            self._send(exc.to_dict(), exc.status_code)
        except AuthError as exc:
            self._send(exc.to_dict(), exc.status)
        except ProjectError as exc:
            self._send({"error": str(exc)}, 400)
        except Exception as exc:
            self._send({"error": str(exc)}, 500)

    def _send_script_cases(self, script, project):
        if not script:
            self._send({"error": "script required"}, 400)
            return
        try:
            order, totals = _load_cases(_resolve_member(project, script))
            self._send({"cases": [{"no": c, "total": totals[c]} for c in order]})
        except ProjectError as exc:
            self._send({"error": str(exc)}, 400)
        except Exception as exc:
            self._send({"error": str(exc)}, 400)

    def do_POST(self):
        if not self._authenticate_request():
            return
        if not self._assert_ai_origin():
            return
        path = urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length", 0))
            if path == "/api/files/upload":
                if length <= 0:
                    self._send({"error": "上传内容为空"}, 400)
                    return
                if length > MAX_UPLOAD_BYTES:
                    self._send({"error": "单个文件不能超过 1GB"}, 413)
                    return
                query = parse_qs(urlparse(self.path).query)
                project, _, _ = _active_scope()
                self._require_active_editor()
                result = save_uploaded_file(
                    project,
                    (query.get("scope") or ["project"])[0],
                    (query.get("path") or ["."])[0],
                    (query.get("name") or [""])[0],
                    length,
                    self.rfile.read,
                    overwrite=(query.get("overwrite") or ["0"])[0] == "1",
                )
                if result.get("exists"):
                    self._send({
                        "ok": False,
                        "error": "同名文件已存在: " + str(result.get("name") or ""),
                        "code": "exists",
                    }, 409)
                    return
                result["ok"] = True
                self._send(result)
                return
            data = json.loads(self.rfile.read(length) or b"{}")
            if path == "/api/auth/login":
                if not MULTIUSER or AUTH is None:
                    raise AuthError(
                        "当前服务未启用多用户模式",
                        400,
                        "multiuser_required",
                    )
                origin = self._request_origin()
                host = str(
                    (getattr(self, "headers", None) or {}).get("Host") or ""
                ).strip()
                if origin and host and urlparse(origin).netloc != host:
                    raise AuthError(
                        "跨站登录请求已被拒绝",
                        403,
                        "cross_origin_rejected",
                    )
                username = str(data.get("username") or "").strip()
                password = str(data.get("password") or "")
                key = self._login_key(username)
                if self._login_blocked(key):
                    self._send({
                        "ok": False,
                        "error": "登录失败次数过多，请 5 分钟后再试",
                        "code": "too_many_attempts",
                    }, 429)
                    return
                try:
                    user = AUTH.authenticate(username, password)
                except AuthError:
                    self._record_login_failure(key)
                    raise
                self._clear_login_failures(key)
                token = AUTH.create_session(user.id)
                AUTH.audit(user.id, "auth.login", detail=user.username)
                self._send({
                    "ok": True,
                    "user": user.to_dict(),
                    "token": token,
                }, headers=[self._session_cookie(token)])
                return
            if path == "/api/auth/logout":
                token, _ = self._request_token()
                if token and AUTH is not None:
                    AUTH.revoke_session(token)
                self._send(
                    {"ok": True},
                    headers=[self._expired_cookie()],
                )
                return
            if MULTIUSER and path.startswith("/api/") and not path.startswith((
                "/api/auth/",
                "/api/admin/",
                "/api/projects/",
                "/api/software/",
                "/api/ai/settings",
                "/api/ai/connections",
                "/api/ai/skills",
            )):
                self._require_active_editor()
            if MULTIUSER and path.startswith((
                "/api/software/",
                "/api/ai/settings",
                "/api/ai/connections",
                "/api/ai/skills",
            )):
                _require_admin()
            if path == "/api/ai/settings/save":
                settings = set_byok(
                    base_url=data.get("base_url"),
                    model=data.get("model"),
                    api_key=data.get("api_key") or "",
                    timeout_sec=data.get("timeout_sec", 60),
                    keep_existing_key=True,
                )
                self._send({"ok": True, "settings": settings})
                return
            if path == "/api/ai/connections/save":
                self._send(save_connection(
                    data.get("connection"),
                    keep_existing_key=data.get("keep_existing_key") is not False,
                ))
                return
            if path == "/api/ai/connections/activate":
                self._send(activate_connection(str(data.get("id") or "")))
                return
            if path == "/api/ai/connections/delete":
                self._send(delete_connection(str(data.get("id") or "")))
                return
            if path == "/api/ai/connections/clear":
                self._send(clear_all_connections())
                return
            if path == "/api/ai/connections/models":
                self._send({
                    "ok": True,
                    "models": list_models(
                        data.get("connection"),
                        keep_existing_key=data.get("keep_existing_key") is not False,
                    ),
                })
                return
            if path == "/api/ai/settings/test":
                config = build_test_config(
                    base_url=data.get("base_url"),
                    model=data.get("model"),
                    api_key=data.get("api_key") or "",
                    timeout_sec=data.get("timeout_sec", 60),
                    keep_existing_key=True,
                )
                result = OpenAICompatibleProvider(config).test_connection()
                self._send({"ok": True, "test": result})
                return
            if path == "/api/ai/connections/test":
                config = build_connection_test_config(
                    data.get("connection"),
                    keep_existing_key=data.get("keep_existing_key") is not False,
                )
                result = OpenAICompatibleProvider(config).test_connection()
                self._send({"ok": True, "test": result})
                return
            if path == "/api/ai/settings/clear":
                self._send({"ok": True, "settings": clear_byok()})
                return
            if path == "/api/projects/create":
                _assert_project_management_available("新建")
                project = STORE.create(
                    data.get("name"),
                    data.get("software_key"),
                    data.get("description") or "",
                )
                if MULTIUSER and AUTH is not None:
                    user = _current_user()
                    if user is not None:
                        AUTH.set_member(project.id, user.id, "owner")
                        AUTH.set_active_project(user.id, project.id)
                        AUTH.audit(user.id, "project.create", project.id, project.name)
                if not MULTIUSER:
                    _reset_run_state(project)
                self._send({"ok": True, "current": _project_payload(project)})
            elif path == "/api/projects/activate":
                project_id = str(data.get("project_id") or "")
                project = STORE.get(project_id)
                _require_project_role(project, "viewer")
                if MULTIUSER and AUTH is not None:
                    user = _current_user()
                    if user is not None:
                        AUTH.set_active_project(user.id, project.id)
                else:
                    _reset_run_state(project)
                    project = STORE.set_active(project_id)
                self._send({"ok": True, "current": _project_payload(project)})
            elif path == "/api/projects/open":
                _assert_project_management_available("打开")
                project = STORE.open_existing(data.get("path"))
                if MULTIUSER and AUTH is not None:
                    user = _current_user()
                    if user is not None:
                        AUTH.set_member(project.id, user.id, "owner")
                        AUTH.set_active_project(user.id, project.id)
                        AUTH.audit(user.id, "project.open", project.id, str(data.get("path") or ""))
                if not MULTIUSER:
                    _reset_run_state(project)
                self._send({"ok": True, "current": _project_payload(project)})
            elif path == "/api/projects/save":
                project_id = str(data.get("project_id") or "")
                project = STORE.get(project_id)
                _require_project_role(project, "editor")
                _assert_project_management_available("保存", project)
                with _project_write_lock(project.id):
                    _check_revision(project, data)
                    project = STORE.update_metadata(
                        project_id,
                        data.get("name"),
                        data.get("description") or "",
                        data.get("software_key"),
                    )
                if MULTIUSER and AUTH is not None:
                    user = _current_user()
                    if user is not None:
                        AUTH.audit(user.id, "project.update", project.id, project.name)
                self._send({
                    "ok": True,
                    "project": _project_payload(project),
                    "current": _project_payload(_project_for_user()),
                })
            elif path == "/api/projects/delete":
                project_id = str(data.get("project_id") or "")
                project = STORE.get(project_id)
                _require_project_role(project, "owner")
                confirm_name = str(data.get("confirm_name") or "").strip()
                if confirm_name != project.name:
                    raise ProjectError("请输入完整项目名称以确认删除")
                _assert_project_management_available("删除", project)
                release_log_file()
                STORE.delete(project_id)
                with RUN_HISTORY_LOCK:
                    RUN_HISTORY.pop(project_id, None)
                if AUTH is not None:
                    AUTH.remove_project(project_id)
                user = _current_user()
                if MULTIUSER and AUTH is not None and user is not None:
                    AUTH.audit(user.id, "project.delete", project_id, project.name)
                try:
                    current = _project_for_user()
                except AuthError:
                    current = None
                if current is not None and not MULTIUSER:
                    _reset_run_state(current)
                self._send({
                    "ok": True,
                    "current": _project_payload(current) if current else None,
                })
            elif path == "/api/projects/members/add":
                if not MULTIUSER or AUTH is None:
                    raise AuthError(
                        "该接口仅在多用户模式下可用", 400, "multiuser_required"
                    )
                project = STORE.get(
                    str(data.get("project_id") or _project_for_user().id)
                )
                _require_project_role(project, "owner")
                role = str(data.get("role") or "editor")
                target = None
                if data.get("user_id") not in (None, ""):
                    try:
                        target = AUTH.get_user(int(data.get("user_id")))
                    except (TypeError, ValueError):
                        raise ProjectError("user_id 必须是整数")
                if target is None:
                    target = AUTH.get_user_by_name(str(data.get("username") or ""))
                if target is None:
                    raise ProjectError("用户不存在，请先创建账号")
                if role != "owner":
                    members = AUTH.list_members(project.id)
                    owners = [m for m in members if m["role"] == "owner"]
                    if (
                        any(m["user_id"] == target.id for m in owners)
                        and len(owners) <= 1
                    ):
                        raise ProjectError("项目至少需要保留一个所有者")
                AUTH.set_member(project.id, target.id, role)
                user = _current_user()
                AUTH.audit(
                    user.id if user else None,
                    "project.member.add",
                    project.id,
                    f"{target.username}:{role}",
                )
                self._send({
                    "ok": True,
                    "members": AUTH.list_members(project.id),
                })
            elif path == "/api/projects/members/remove":
                if not MULTIUSER or AUTH is None:
                    raise AuthError(
                        "该接口仅在多用户模式下可用", 400, "multiuser_required"
                    )
                project = STORE.get(
                    str(data.get("project_id") or _project_for_user().id)
                )
                _require_project_role(project, "owner")
                target_id = int(data.get("user_id") or 0)
                members = AUTH.list_members(project.id)
                target = next(
                    (m for m in members if m["user_id"] == target_id), None
                )
                if target is None:
                    raise ProjectError("该用户不是项目成员")
                if target["role"] == "owner" and sum(
                    1 for m in members if m["role"] == "owner"
                ) <= 1:
                    raise ProjectError("项目至少需要保留一个所有者")
                AUTH.remove_member(project.id, target_id)
                user = _current_user()
                AUTH.audit(
                    user.id if user else None,
                    "project.member.remove",
                    project.id,
                    target["username"],
                )
                self._send({
                    "ok": True,
                    "members": AUTH.list_members(project.id),
                })
            elif path == "/api/admin/users/create":
                admin = _require_admin()
                assert AUTH is not None
                user = AUTH.create_user(
                    str(data.get("username") or ""),
                    str(data.get("password") or ""),
                    str(data.get("display_name") or ""),
                    str(data.get("role") or "user"),
                )
                AUTH.audit(
                    admin.id, "user.create", detail=f"{user.username}:{user.role}"
                )
                self._send({"ok": True, "user": user.to_dict()})
            elif path == "/api/admin/users/update":
                admin = _require_admin()
                assert AUTH is not None
                user_id = int(data.get("user_id") or 0)
                user = AUTH.update_user(
                    user_id,
                    password=(
                        str(data.get("password"))
                        if data.get("password") not in (None, "")
                        else None
                    ),
                    display_name=(
                        str(data.get("display_name"))
                        if "display_name" in data
                        else None
                    ),
                    role=(
                        str(data.get("role"))
                        if data.get("role") not in (None, "")
                        else None
                    ),
                    active=(
                        bool(data.get("active"))
                        if "active" in data
                        else None
                    ),
                )
                AUTH.audit(
                    admin.id, "user.update", detail=f"{user.username}:{user.role}"
                )
                self._send({"ok": True, "user": user.to_dict()})
            elif path == "/api/admin/users/delete":
                admin = _require_admin()
                assert AUTH is not None
                user_id = int(data.get("user_id") or 0)
                if user_id == admin.id:
                    raise ProjectError("不能删除当前登录账号")
                target = AUTH.get_user(user_id)
                if target is None:
                    raise ProjectError("用户不存在")
                sole_owner_of = []
                for project in STORE.projects():
                    members = AUTH.list_members(project.id)
                    owners = [m for m in members if m["role"] == "owner"]
                    if (
                        len(owners) == 1
                        and owners[0]["user_id"] == target.id
                    ):
                        sole_owner_of.append(project.name)
                if sole_owner_of:
                    raise ProjectError(
                        "该用户是以下项目的唯一所有者，请先转移所有权: "
                        + "、".join(sole_owner_of)
                    )
                AUTH.delete_user(user_id)
                AUTH.audit(
                    admin.id, "user.delete", detail=target.username
                )
                self._send({"ok": True})
            elif path == "/api/software/import":
                if STATE["running"]:
                    raise ProjectError("任务运行期间不能导入或更新被测软件")
                source_path = str(data.get("path") or "").strip()
                if not source_path:
                    raise ProjectError("请选择要导入的程序或专用程序文件夹")
                try:
                    adapter = get_adapter(
                        str(data.get("software_key") or ""), SOFTWARE_LIBRARY
                    )
                except SoftwareAdapterError as exc:
                    raise ProjectError(str(exc)) from exc
                if adapter.status != "available":
                    raise ProjectError(
                        f"{adapter.display_name} 尚未实现，不能导入为可运行软件"
                    )
                try:
                    imported = SOFTWARE_LIBRARY.import_source(
                        adapter,
                        source_path,
                        data.get("version") or "",
                    )
                except SoftwareLibraryError as exc:
                    raise ProjectError(str(exc)) from exc
                self._send({
                    "ok": True,
                    "software": imported,
                    **_software_payload(),
                })
            elif path == "/api/software/create":
                if STATE["running"]:
                    raise ProjectError("任务运行期间不能新增被测软件")
                try:
                    definition = SOFTWARE_LIBRARY.create_custom_definition(data)
                except SoftwareLibraryError as exc:
                    raise ProjectError(str(exc)) from exc
                self._send({
                    "ok": True,
                    "definition": definition,
                    "software": next(
                        (
                            item for item in software_catalog(SOFTWARE_LIBRARY)
                            if item["key"] == definition["software_key"]
                        ),
                        None,
                    ),
                })
            elif path == "/api/software/update":
                if STATE["running"]:
                    raise ProjectError("任务运行期间不能修改被测软件配置")
                software_key = str(data.get("software_key") or "").strip()
                try:
                    adapter = get_adapter(software_key, SOFTWARE_LIBRARY)
                except SoftwareAdapterError as exc:
                    raise ProjectError(str(exc)) from exc
                try:
                    definition = SOFTWARE_LIBRARY.update_definition(adapter, data)
                except SoftwareLibraryError as exc:
                    raise ProjectError(str(exc)) from exc
                self._send({
                    "ok": True,
                    "definition": definition,
                    "software": next(
                        (
                            item for item in software_catalog(SOFTWARE_LIBRARY)
                            if item["key"] == definition["software_key"]
                        ),
                        None,
                    ),
                })
            elif path == "/api/software/delete":
                if STATE["running"]:
                    raise ProjectError("任务运行期间不能删除被测软件")
                software_key = str(data.get("software_key") or "").strip()
                try:
                    adapter = get_adapter(software_key, SOFTWARE_LIBRARY)
                except SoftwareAdapterError as exc:
                    raise ProjectError(str(exc)) from exc
                if not getattr(adapter, "user_defined", False):
                    raise ProjectError("内置软件不能删除")
                in_use = [
                    project.name
                    for project in STORE.projects()
                    if project.software_key == adapter.key
                ]
                if in_use:
                    raise ProjectError(
                        "以下项目仍在使用该软件，请先删除项目: "
                        + "、".join(in_use)
                    )
                try:
                    SOFTWARE_LIBRARY.remove_custom_definition(adapter.key)
                except SoftwareLibraryError as exc:
                    raise ProjectError(str(exc)) from exc
                self._send({"ok": True, **_software_payload()})
            elif path == "/api/stop":
                project, _, _ = _active_scope()
                if not STATE["running"] or STATE["project_id"] != project.id:
                    raise ProjectError("当前项目没有正在运行的任务")
                STATE["stop_event"].set()
                if MULTIUSER and AUTH is not None:
                    user = _current_user()
                    AUTH.audit(
                        user.id if user else None,
                        "run.stop",
                        project.id,
                    )
                self._send({"ok": True})
            elif path == "/api/logs/clear":
                if STATE["running"]:
                    raise ProjectError("任务运行期间不能清空日志")
                project, _, _ = _active_scope()
                self._send(clear_logfile(project))
            elif path == "/api/run":
                ok, msg = start_run(
                    data.get("script"), data.get("check"), data.get("exe"),
                    data.get("mode"), data.get("workers"))
                self._send({"ok": ok, "message": msg}, 200 if ok else 400)
            elif path == "/api/path/project-relative":
                project, _, _ = _active_scope()
                self._send(project_relative_path(
                    data.get("path"),
                    require_input=bool(data.get("require_input")),
                    project=project,
                ))
            elif path == "/api/ai/input/plan":
                project, _, _ = _active_scope()
                input_path = _resolve_ai_input_path(project, data.get("path"))
                edits = data.get("edits")
                if edits is not None and not isinstance(edits, list):
                    raise ProjectError("edits 必须是数组")
                self._send(plan_input_edit(
                    project,
                    input_path,
                    instruction=str(data.get("instruction") or ""),
                    edits=edits,
                    profile=str(data.get("format") or data.get("profile") or ""),
                ))
            elif path == "/api/ai/input/preview":
                project, _, _ = _active_scope()
                self._send(preview_input_plan(
                    project, str(data.get("session_id") or "")
                ))
            elif path == "/api/ai/input/apply":
                project, _, _ = _active_scope()
                self._send(apply_input_plan(
                    project,
                    str(data.get("session_id") or ""),
                    approved=data.get("approved") is True,
                ))
            elif path == "/api/ai/input/rollback":
                project, _, _ = _active_scope()
                self._send(rollback_input_plan(
                    project,
                    str(data.get("session_id") or ""),
                    approved=data.get("approved") is True,
                ))
            elif path == "/api/ai/script/plan":
                project, _, _ = _active_scope()
                intent = data.get("intent")
                if intent is not None and not isinstance(intent, dict):
                    raise ProjectError("intent 必须是对象")
                self._send(plan_script_generation(
                    project,
                    instruction=str(data.get("instruction") or ""),
                    intent=intent,
                    script_path=str(data.get("script_path") or ""),
                    overwrite=data.get("overwrite") is True,
                    software_key=str(data.get("software_key") or ""),
                    input_card=str(data.get("input_card") or ""),
                    library=SOFTWARE_LIBRARY,
                ))
            elif path == "/api/ai/script/preview":
                project, _, _ = _active_scope()
                self._send(preview_script_generation(
                    project,
                    str(data.get("session_id") or ""),
                    SOFTWARE_LIBRARY,
                ))
            elif path == "/api/ai/script/create":
                project, _, _ = _active_scope()
                self._send(create_script_generation(
                    project,
                    str(data.get("session_id") or ""),
                    approved=data.get("approved") is True,
                    library=SOFTWARE_LIBRARY,
                ))
            elif path == "/api/ai/script/rollback":
                project, _, _ = _active_scope()
                self._send(rollback_script_generation(
                    project,
                    str(data.get("session_id") or ""),
                    approved=data.get("approved") is True,
                    library=SOFTWARE_LIBRARY,
                ))
            elif path == "/api/ai/workflow/plan":
                project, _, _ = _active_scope()
                intent = data.get("intent")
                if intent is not None and not isinstance(intent, dict):
                    raise ProjectError("intent 必须是对象")
                self._send(plan_workflow(
                    project,
                    skill_id=str(data.get("skill_id") or ""),
                    intent=intent,
                    instruction=str(data.get("instruction") or ""),
                    run_mode=str(data.get("run_mode") or ""),
                    max_workers=data.get("max_workers"),
                    library=SOFTWARE_LIBRARY,
                ))
            elif path == "/api/ai/agent/start":
                project, _, _ = _active_scope()
                self._send(AgentRuntime(
                    project,
                    SOFTWARE_LIBRARY,
                ).start(
                    message=str(data.get("message") or ""),
                    skill_id=str(data.get("skill_id") or ""),
                    references=data.get("references"),
                    intent=data.get("intent"),
                    run_mode=str(data.get("run_mode") or ""),
                    max_workers=data.get("max_workers"),
                ))
            elif path in {
                "/api/ai/agent/message",
                "/api/ai/agent/run",
            }:
                project, _, _ = _active_scope()
                self._send(AgentRuntime(
                    project,
                    SOFTWARE_LIBRARY,
                ).run_turn(
                    str(data.get("session_id") or ""),
                    message=str(data.get("message") or ""),
                    references=data.get("references"),
                    intent=data.get("intent"),
                    run_mode=str(data.get("run_mode") or ""),
                    max_workers=data.get("max_workers"),
                ))
            elif path == "/api/ai/agent/cancel":
                project, _, _ = _active_scope()
                self._send(AgentRuntime(
                    project,
                    SOFTWARE_LIBRARY,
                ).cancel(str(data.get("session_id") or "")))
            elif path == "/api/ai/agent/retry":
                project, _, _ = _active_scope()
                self._send(AgentRuntime(
                    project,
                    SOFTWARE_LIBRARY,
                ).retry(str(data.get("session_id") or "")))
            elif path == "/api/ai/agent/regenerate":
                project, _, _ = _active_scope()
                self._send(AgentRuntime(
                    project,
                    SOFTWARE_LIBRARY,
                ).regenerate_last(str(data.get("session_id") or "")))
            elif path == "/api/ai/agent/rename":
                project, _, _ = _active_scope()
                self._send(AgentRuntime(
                    project,
                    SOFTWARE_LIBRARY,
                ).rename_session(
                    str(data.get("session_id") or ""),
                    str(data.get("title") or ""),
                ))
            elif path == "/api/ai/agent/delete":
                project, _, _ = _active_scope()
                self._send(AgentRuntime(
                    project,
                    SOFTWARE_LIBRARY,
                ).delete_session(str(data.get("session_id") or "")))
            elif path == "/api/ai/agent/workflow/sync":
                project, _, _ = _active_scope()
                self._send(AgentRuntime(
                    project,
                    SOFTWARE_LIBRARY,
                ).sync_workflow(str(data.get("session_id") or "")))
            elif path == "/api/ai/skills/save":
                self._send(save_skill(
                    data.get("manifest"),
                    original_id=str(data.get("original_id") or ""),
                ))
            elif path == "/api/ai/skills/delete":
                self._send(delete_skill(str(data.get("id") or "")))
            elif path == "/api/ai/skills/import":
                self._send(import_skill(
                    data.get("manifest"),
                    replace=data.get("replace") is not False,
                ))
            elif path == "/api/ai/workflow/apply":
                project, _, _ = _active_scope()
                self._send(apply_workflow(
                    project,
                    str(data.get("session_id") or ""),
                    approvals=data.get("approvals"),
                    library=SOFTWARE_LIBRARY,
                ))
            elif path == "/api/ai/workflow/run":
                project, _, _ = _active_scope()
                workflow_result = run_workflow(
                    project,
                    str(data.get("session_id") or ""),
                    execution_approved=data.get("execution_approved") is True,
                    state=STATE,
                    state_lock=LOCK,
                    library=SOFTWARE_LIBRARY,
                )
                _remember_run_state()
                self._send(workflow_result)
            elif path == "/api/ai/workflow/diagnose":
                project, _, _ = _active_scope()
                self._send(diagnose_workflow(
                    project,
                    str(data.get("session_id") or ""),
                    SOFTWARE_LIBRARY,
                ))
            elif path == "/api/ai/workflow/rollback":
                project, _, _ = _active_scope()
                self._send(rollback_workflow(
                    project,
                    str(data.get("session_id") or ""),
                    approved=data.get("approved") is True,
                    library=SOFTWARE_LIBRARY,
                ))
            elif path == "/api/ai/context/resolve":
                project, _, _ = _active_scope()
                self._send({
                    "ok": True,
                    "references": parse_references(
                        str(data.get("text") or ""),
                        project.root,
                    ),
                })
            elif path == "/api/relap/input/parse":
                text = data.get("text")
                if not isinstance(text, str) or not text.strip():
                    self._send({"error": "请输入 RELAP5 输入卡内容"}, 400)
                    return
                filename = str(data.get("filename") or "pasted.i").strip() or "pasted.i"
                self._send(parse_relap_input_text(text, filename=filename))
            elif path == "/api/input/parse":
                text = data.get("text")
                if not isinstance(text, str) or not text.strip():
                    self._send({"error": "请输入输入卡内容"}, 400)
                    return
                filename = (
                    str(data.get("filename") or "pasted.txt").strip()
                    or "pasted.txt"
                )
                self._send(parse_generic_input_text(
                    text,
                    filename=filename,
                    input_format=data.get("format") or data.get("profile"),
                ))
            elif path == "/api/script/save":
                project, _, _ = _active_scope()
                script_path = _resolve_member(project, data.get("path"))
                with _project_write_lock(project.id):
                    _check_revision(project, data)
                    result = save_script(
                        script_path, data.get("cases") or [], project.root
                    )
                    revision = _bump_project_revision(project)
                self._send({**result, "revision": revision})
            elif path == "/api/script/wizard/preview":
                project, _, _ = _active_scope()
                try:
                    cases = build_cases(
                        data.get("spec") or {}, project, SOFTWARE_LIBRARY
                    )
                except ScriptWizardError as exc:
                    raise ProjectError(str(exc)) from exc
                self._send({"ok": True, "cases": cases})
            elif path == "/api/script/wizard/create":
                project, root, _ = _active_scope()
                script_path = _resolve_member(
                    project, data.get("path") or "data/test_data.xlsx"
                )
                try:
                    cases = build_cases(
                        data.get("spec") or {}, project, SOFTWARE_LIBRARY
                    )
                except ScriptWizardError as exc:
                    raise ProjectError(str(exc)) from exc
                if script_path.exists() and not data.get("overwrite"):
                    raise ProjectError(
                        "剧本文件已存在: "
                        + _project_rel(project, script_path)
                        + "；请确认覆盖或换一个文件名"
                    )
                with _project_write_lock(project.id):
                    _check_revision(project, data)
                    script_path.parent.mkdir(parents=True, exist_ok=True)
                    result = save_script(script_path, cases, root)
                    revision = _bump_project_revision(project)
                self._send({**result, "cases": cases, "revision": revision})
            elif path == "/api/inputs/batch/scan":
                project, _, _ = _active_scope()
                try:
                    result = scan_batch_inputs(
                        data.get("paths") or [],
                        data.get("folder") or "",
                        recursive=data.get("recursive") is not False,
                        software_key=str(
                            data.get("software_key")
                            or getattr(project, "software_key", "")
                            or ""
                        ),
                    )
                except InputBatchError as exc:
                    raise ProjectError(str(exc)) from exc
                self._send(result)
            elif path == "/api/inputs/batch/manifest":
                project, _, _ = _active_scope()
                try:
                    result = parse_batch_manifest(
                        data.get("path") or "", project
                    )
                except InputBatchError as exc:
                    raise ProjectError(str(exc)) from exc
                self._send(result)
            elif path == "/api/inputs/batch/import":
                project, _, _ = _active_scope()
                try:
                    with _project_write_lock(project.id):
                        _check_revision(project, data)
                        spec = normalize_batch_spec(
                            data.get("spec") or {}, project, SOFTWARE_LIBRARY
                        )
                        copied = copy_batch_inputs(
                            project, spec["items"], spec["target_dir"]
                        )
                        revision = _bump_project_revision(project)
                except (InputBatchError, ScriptWizardError) as exc:
                    raise ProjectError(str(exc)) from exc
                batch_id = new_batch_id()
                created_rel = [
                    _project_rel(project, path)
                    for path in (copied.get("created") or [])
                ]
                try:
                    report = write_batch_report(project, batch_id, {
                        "kind": "inputs-only",
                        "created": created_rel,
                        "target_dir": copied["target_dir"],
                        "items": copied["items"],
                    })
                except OSError as exc:
                    report = {"error": str(exc)}
                self._send({
                    **{key: value for key, value in copied.items() if key != "created"},
                    "ok": True,
                    "report": report,
                    "batch_id": batch_id,
                    "revision": revision,
                })
            elif path == "/api/inputs/batch/list":
                project, _, _ = _active_scope()
                self._send({
                    "ok": True,
                    **list_batch_reports(
                        project, _query_int(data.get("limit"), 20, 1, 100)
                    ),
                })
            elif path == "/api/inputs/batch/rollback":
                project, _, _ = _active_scope()
                try:
                    with _project_write_lock(project.id):
                        _check_revision(project, data)
                        result = rollback_batch(project, data.get("batch_id"))
                        revision = _bump_project_revision(project)
                except InputBatchError as exc:
                    raise ProjectError(str(exc)) from exc
                self._send({**result, "ok": True, "revision": revision})
            elif path == "/api/script/batch/preview":
                project, root, _ = _active_scope()
                try:
                    cases = build_batch_cases(
                        data.get("spec") or {}, project, SOFTWARE_LIBRARY
                    )
                    mode = _batch_write_mode(data)
                    batch_size = batch_size_value(data.get("batch_size"))
                    existing_case_count = 0
                    renamed = []
                    if mode == "append" and data.get("path"):
                        script_path = _resolve_member(project, data.get("path"))
                        if script_path.is_file():
                            loaded = read_script(script_path, root)
                            if loaded.get("error"):
                                raise ProjectError(str(loaded["error"]))
                            existing_cases = loaded.get("cases") or []
                            existing_case_count = len(existing_cases)
                            renamed = dedupe_batch_case_numbers(
                                cases,
                                [case.get("no") for case in existing_cases],
                                (data.get("spec") or {}).get("run_dir_template")
                                or "test_cases/{case}",
                            )
                    script_targets = []
                    if data.get("path"):
                        script_targets = _batch_script_targets(
                            project,
                            data.get("path"),
                            len(cases),
                            batch_size,
                            mode,
                        )
                except (InputBatchError, ScriptWizardError) as exc:
                    raise ProjectError(str(exc)) from exc
                chunks = split_batch_cases(cases, batch_size)
                paths = [
                    _project_rel(project, target)
                    for target in script_targets
                ]
                batches = [
                    {
                        "index": index,
                        "path": paths[index - 1] if index - 1 < len(paths) else "",
                        "case_count": len(chunk),
                        "step_count": sum(
                            len(case.get("rows") or []) for case in chunk
                        ),
                        "case_numbers": [case.get("no") for case in chunk],
                    }
                    for index, chunk in enumerate(chunks, start=1)
                ]
                self._send({
                    "ok": True,
                    "cases": cases,
                    "case_count": len(cases),
                    "mode": mode,
                    "batch_size": batch_size,
                    "batch_count": len(chunks),
                    "batches": batches,
                    "existing_case_count": existing_case_count,
                    "total_case_count": existing_case_count + len(cases),
                    "renamed": renamed,
                    "step_count": sum(
                        len(case.get("rows") or []) for case in cases
                    ),
                })
            elif path == "/api/script/batch/create":
                project, root, _ = _active_scope()
                primary_path = _resolve_member(
                    project, data.get("path") or "data/batch_test.xlsx"
                )
                if primary_path.suffix.lower() != ".xlsx":
                    raise ProjectError("批量建剧的剧本文件必须使用 .xlsx 扩展名")
                try:
                    spec = normalize_batch_spec(
                        data.get("spec") or {}, project, SOFTWARE_LIBRARY
                    )
                    batch_size = batch_size_value(data.get("batch_size"))
                except (InputBatchError, ScriptWizardError) as exc:
                    raise ProjectError(str(exc)) from exc
                mode = _batch_write_mode(data)
                enabled_count = sum(
                    1 for item in spec["items"] if item["enabled"]
                )
                script_targets = _batch_script_targets(
                    project,
                    data.get("path") or "data/batch_test.xlsx",
                    enabled_count,
                    batch_size,
                    mode,
                )

                copied: dict = {"created": []}
                existing_cases: list[dict] = []
                new_cases: list[dict] = []
                renamed: list[dict] = []
                existing_case_count = 0
                script_entries: list[dict] = []
                saved: dict | None = None
                cases: list[dict] = []
                with _project_write_lock(project.id):
                    _check_revision(project, data)
                    for target in script_targets:
                        existed = target.is_file()
                        if existed and mode == "new":
                            raise ProjectError(
                                "剧本文件已存在: "
                                + _project_rel(project, target)
                                + "；请选择覆盖或追加"
                            )
                        script_entries.append({
                            "path": target,
                            "rel": _project_rel(project, target),
                            "existed": existed,
                            "backup": None,
                            "case_count": 0,
                            "step_count": 0,
                            "case_numbers": [],
                        })
                    if mode == "append" and script_entries[0]["existed"]:
                        loaded = read_script(script_entries[0]["path"], root)
                        if loaded.get("error"):
                            raise ProjectError(str(loaded["error"]))
                        existing_cases = loaded.get("cases") or []
                        existing_case_count = len(existing_cases)
                    try:
                        for entry in script_entries:
                            if not entry["existed"]:
                                continue
                            backup = _unique_backup_path(entry["path"])
                            try:
                                shutil.copy2(entry["path"], backup)
                            except OSError as exc:
                                raise ProjectError(
                                    f"备份原剧本失败: {exc}"
                                ) from exc
                            entry["backup"] = backup
                        copied = copy_batch_inputs(
                            project, spec["items"], spec["target_dir"]
                        )
                        spec["items"] = copied["items"]
                        new_cases = build_batch_cases_from_data(spec)
                        if mode == "append":
                            renamed = dedupe_batch_case_numbers(
                                new_cases,
                                [case.get("no") for case in existing_cases],
                                spec["run_dir_template"],
                            )
                            cases = existing_cases + new_cases
                            chunks = [cases]
                        else:
                            cases = new_cases
                            chunks = split_batch_cases(cases, batch_size)
                        if len(chunks) != len(script_entries):
                            raise ProjectError(
                                "分批数量与剧本路径数量不一致，请重试"
                            )
                        for entry, chunk in zip(script_entries, chunks):
                            entry["path"].parent.mkdir(
                                parents=True, exist_ok=True
                            )
                            current = save_script(entry["path"], chunk, root)
                            if saved is None:
                                saved = current
                            entry["case_count"] = len(chunk)
                            entry["step_count"] = sum(
                                len(case.get("rows") or []) for case in chunk
                            )
                            entry["case_numbers"] = [
                                case.get("no") for case in chunk
                            ]
                        revision = _bump_project_revision(project)
                    except Exception:
                        for entry in script_entries:
                            restored = False
                            try:
                                if entry["backup"] is not None:
                                    shutil.copy2(
                                        entry["backup"], entry["path"]
                                    )
                                    restored = True
                                elif (
                                    entry["existed"] is False
                                    and entry["path"].is_file()
                                ):
                                    entry["path"].unlink(missing_ok=True)
                            except OSError:
                                continue
                            if restored and entry["backup"] is not None:
                                try:
                                    entry["backup"].unlink(missing_ok=True)
                                except OSError:
                                    pass
                        for path in copied.get("created") or []:
                            try:
                                path.unlink(missing_ok=True)
                            except OSError:
                                pass
                        raise
                batch_id = new_batch_id()
                created_rel = [
                    _project_rel(project, path)
                    for path in (copied.get("created") or [])
                ]
                scripts_payload = [
                    {
                        "path": entry["rel"],
                        "backup": (
                            _project_rel(project, entry["backup"])
                            if entry["backup"] is not None else ""
                        ),
                        "existed": bool(entry["existed"]),
                        "case_count": entry["case_count"],
                        "step_count": entry["step_count"],
                        "case_numbers": entry["case_numbers"],
                    }
                    for entry in script_entries
                ]
                backups_rel = [
                    item["backup"] for item in scripts_payload if item["backup"]
                ]
                single = len(scripts_payload) == 1
                first = scripts_payload[0]
                try:
                    report = write_batch_report(project, batch_id, {
                        "kind": "script",
                        "mode": mode,
                        "script": first["path"] if single else "",
                        "script_existed": first["existed"],
                        "scripts": scripts_payload,
                        "existing_case_count": existing_case_count,
                        "new_case_count": len(new_cases),
                        "renamed": renamed,
                        "backup": first["backup"] if single else "",
                        "backups": backups_rel,
                        "created": created_rel,
                        "target_dir": copied["target_dir"],
                        "items": copied["items"],
                    })
                except OSError as exc:
                    report = {"error": str(exc)}
                self._send({
                    **(
                        saved
                        or {"ok": True, "path": first["path"]}
                    ),
                    "cases": cases,
                    "path": first["path"],
                    "scripts": scripts_payload,
                    "script_count": len(scripts_payload),
                    "imported": copied["items"],
                    "counts": copied["counts"],
                    "report": report,
                    "batch_id": batch_id,
                    "mode": mode,
                    "batch_size": batch_size,
                    "existing_case_count": existing_case_count,
                    "new_case_count": len(new_cases),
                    "step_count": sum(
                        item["step_count"] for item in scripts_payload
                    ),
                    "renamed": renamed,
                    "backup": first["backup"] if single else "",
                    "backups": backups_rel,
                    "revision": revision,
                })
            elif path == "/api/script/saveas":
                project, root, _ = _active_scope()
                src = _resolve_member(project, data.get("path"))
                dst = root / "data" / "test_data.xlsx"
                if not project.legacy:
                    STORE.resolve_member(project, dst)
                with _project_write_lock(project.id):
                    _check_revision(project, data)
                    _atomic_copy(src, dst)
                    revision = _bump_project_revision(project)
                self._send({
                    "ok": True,
                    "path": _project_rel(project, dst),
                    "revision": revision,
                })
            elif path == "/api/keywords/save":
                project, root, _ = _active_scope()
                try:
                    with _project_write_lock(project.id):
                        _check_revision(project, data)
                        keyword = save_custom_keyword(
                            root,
                            data.get("keyword") or {},
                            original_name=data.get("original_name") or "",
                        )
                        revision = _bump_project_revision(project)
                except KeywordError as exc:
                    raise ProjectError(str(exc)) from exc
                self._send({
                    "ok": True,
                    "keyword": keyword,
                    "keywords": all_keywords(root),
                    "path": _project_rel(project, root / "keywords.json"),
                    "revision": revision,
                })
            elif path == "/api/keywords/delete":
                project, root, _ = _active_scope()
                try:
                    with _project_write_lock(project.id):
                        _check_revision(project, data)
                        delete_custom_keyword(root, data.get("name") or "")
                        revision = _bump_project_revision(project)
                except KeywordError as exc:
                    raise ProjectError(str(exc)) from exc
                self._send({
                    "ok": True,
                    "keywords": all_keywords(root),
                    "path": _project_rel(project, root / "keywords.json"),
                    "revision": revision,
                })
            elif path == "/api/config/save":
                project, _, config_path = _active_scope()
                cfg = data.get("config") or {}
                if not isinstance(cfg, dict):
                    raise ProjectError("配置必须是键值对象")
                with _project_write_lock(project.id):
                    _check_revision(project, data)
                    _atomic_write_text(
                        config_path,
                        yaml.safe_dump(
                            cfg, allow_unicode=True, sort_keys=False
                        ),
                    )
                    revision = _bump_project_revision(project)
                self._send({
                    "ok": True,
                    "current": _project_payload(STORE.get(project.id)),
                    "revision": revision,
                })
            else:
                self._send({"error": "not found"}, 404)
        except AIAgentError as exc:
            self._send(exc.to_dict(), exc.status_code)
        except ContextReferenceError as exc:
            self._send(exc.to_dict(), exc.status_code)
        except BYOKError as exc:
            self._send(exc.to_dict(), exc.status_code)
        except ProviderError as exc:
            self._send(exc.to_dict(), exc.status_code)
        except AuthError as exc:
            self._send(exc.to_dict(), exc.status)
        except RevisionConflict as exc:
            self._send({
                "ok": False,
                "error": str(exc),
                "code": "revision_conflict",
                "current_revision": exc.current,
            }, 409)
        except ProjectError as exc:
            self._send({"error": str(exc)}, 400)
        except Exception as exc:
            self._send({"error": str(exc)}, 500)


def main():
    global MULTIUSER, AUTH, SESSION_HOURS, COOKIE_SECURE
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument(
        "--multiuser",
        action="store_true",
        help="启用账号、项目成员与登录页面（集中式部署）",
    )
    parser.add_argument(
        "--db",
        default=str(ROOT / "data" / "prisma_users.db"),
        help="多用户账号数据库路径",
    )
    parser.add_argument("--admin-user", default="admin")
    parser.add_argument(
        "--admin-password",
        default=os.environ.get("PRISMA_ADMIN_PASSWORD", ""),
        help="首次启动时管理员密码；不填则随机生成并打印一次",
    )
    parser.add_argument("--session-hours", type=float, default=12.0)
    parser.add_argument("--cookie-secure", action="store_true")
    parser.add_argument(
        "--tls-cert",
        default="",
        help="内置 HTTPS 证书路径（与 --tls-key 同时使用）",
    )
    parser.add_argument(
        "--tls-key",
        default="",
        help="内置 HTTPS 私钥路径（与 --tls-cert 同时使用）",
    )
    parser.add_argument(
        "--allowed-origin",
        action="append",
        default=[],
        help="额外允许的浏览器来源，例如 https://prisma.example.com",
    )
    args = parser.parse_args()
    MULTIUSER = bool(args.multiuser)
    if bool(args.tls_cert) != bool(args.tls_key):
        parser.error("--tls-cert 与 --tls-key 必须同时提供")
    tls_cert = Path(args.tls_cert).expanduser() if args.tls_cert else None
    tls_key = Path(args.tls_key).expanduser() if args.tls_key else None
    if tls_cert is not None and (
        tls_key is None or not tls_cert.is_file() or not tls_key.is_file()
    ):
        parser.error(f"HTTPS 证书或私钥不存在: {tls_cert} / {tls_key}")
    if (
        args.host not in {"127.0.0.1", "localhost", "::1"}
        and not MULTIUSER
    ):
        parser.error("对外监听必须同时启用 --multiuser，避免无认证暴露 API")
    SESSION_HOURS = max(1.0, float(args.session_hours))
    COOKIE_SECURE = bool(args.cookie_secure)
    ALLOWED_ORIGINS.update(
        str(origin).strip().rstrip("/")
        for origin in args.allowed_origin
        if str(origin).strip()
    )
    if MULTIUSER:
        AUTH = UserStore(args.db, SESSION_HOURS)
        try:
            admin, generated = AUTH.ensure_admin(
                args.admin_user, args.admin_password or None
            )
        except AuthError as exc:
            print(f"[multiuser] 启动失败: {exc}", flush=True)
            raise SystemExit(2) from exc
        print(
            f"[multiuser] 账号库: {AUTH.path}", flush=True
        )
        print(
            f"[multiuser] 管理员: {admin.username}", flush=True
        )
        if generated:
            print(
                "[multiuser] 首次启动，管理员初始密码（仅显示一次）: "
                f"{generated}",
                flush=True,
            )
    init_log()
    logger = logging.getLogger("prisma")
    handler = BufferLogHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S"))
    logger.addHandler(handler)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    if tls_cert is not None:
        tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_context.minimum_version = ssl.TLSVersion.TLSv1_2
        tls_context.load_cert_chain(str(tls_cert), str(tls_key))
        server.socket = tls_context.wrap_socket(server.socket, server_side=True)
    host, port = server.server_address[:2]
    mode = "multiuser" if MULTIUSER else "single-user"
    scheme = "https" if tls_cert is not None else "http"
    print(f"Prisma API ({mode}) on {scheme}://{host}:{port}", flush=True)
    if tls_cert is not None and not COOKIE_SECURE:
        print(
            "已启用 HTTPS，但未设置 --cookie-secure；建议为会话 Cookie 开启 Secure。",
            flush=True,
        )
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        print(
            "请通过反向代理（建议 HTTPS）对外提供服务，并设置 "
            "--cookie-secure 与 --allowed-origin。",
            flush=True,
        )
    server.serve_forever()


if __name__ == "__main__":
    main()
