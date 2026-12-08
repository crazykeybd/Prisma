"""User-editable, server-validated skills for the PRISMA AI assistant.

Skill manifests live in the application ``skills/`` folder. The model never
receives a skill path, cannot read skill files, and cannot modify skills. It
only sees normalized descriptive fields and a content hash computed by the
server.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ai.input_agent import AIAgentError
from common.util_prisma import ROOT


WORKFLOW_STAGES = (
    "plan",
    "apply",
    "run",
    "status",
    "diagnose",
    "rollback",
    "audit",
)

SKILLS_DIR = ROOT / "skills"

SCHEMA_VERSION = 1
MANIFEST_FIELDS = frozenset({
    "schema_version",
    "id",
    "name",
    "version",
    "description",
    "software_keys",
    "capabilities",
    "enabled",
})
BUILT_IN_SKILL_IDS = frozenset({
    "nusolsys-lmr-workflow",
    "relap5-test-workflow",
})
DEFAULT_SKILL_IDS = {
    "nusolsyslmr": "nusolsys-lmr-workflow",
    "relap5": "relap5-test-workflow",
}

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,59}$")
_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,39}$")


class SkillError(AIAgentError):
    """Raised when a skill is invalid, unavailable, or not applicable."""


@dataclass(frozen=True)
class RegisteredSkill:
    id: str
    name: str
    version: str
    description: str
    software_keys: tuple[str, ...]
    capabilities: tuple[str, ...]
    enabled: bool
    manifest: dict[str, Any]

    @property
    def sha256(self) -> str:
        encoded = json.dumps(
            self.manifest,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def to_dict(self) -> dict:
        """Return only model-safe descriptive fields."""
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "software_keys": list(self.software_keys),
            "capabilities": list(self.capabilities),
            "read_only": True,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class SkillDocument:
    """A manifest as shown in the local skill manager."""

    file_name: str
    skill: RegisteredSkill | None
    error: str = ""

    @property
    def valid(self) -> bool:
        return self.skill is not None

    def to_dict(self, software_key: str = "") -> dict:
        skill = self.skill
        payload: dict[str, Any] = {
            "file_name": self.file_name,
            "id": skill.id if skill else Path(self.file_name).stem,
            "valid": self.valid,
            "error": self.error,
            "built_in": bool(
                skill and skill.id in BUILT_IN_SKILL_IDS
            ),
            "default_for": (
                software_key
                if skill
                and skill.enabled
                and DEFAULT_SKILL_IDS.get(software_key) == skill.id
                else ""
            ),
            "original_id": skill.id if skill else "",
        }
        if skill:
            payload.update(skill.to_dict())
            payload["enabled"] = skill.enabled
            payload["manifest"] = dict(skill.manifest)
        return payload


def _fail(message: str, code: str = "invalid_skill", status_code: int = 400) -> None:
    raise SkillError(message, code=code, status_code=status_code)


def _text(value: Any, field: str, *, limit: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        _fail(f"{field} 必须是字符串")
    result = value.strip()
    if not result and not allow_empty:
        _fail(f"{field} 不能为空")
    if len(result) > limit:
        _fail(f"{field} 不能超过 {limit} 个字符")
    return result


def _string_list(value: Any, field: str, *, pattern: re.Pattern, limit: int) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or len(value) > limit:
        _fail(f"{field} 必须是 1 到 {limit} 个标识的数组")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            _fail(f"{field} 含有非法标识: {str(item)[:60]}")
        cleaned = item.strip()
        if not pattern.fullmatch(cleaned):
            _fail(f"{field} 含有非法标识: {str(item)[:60]}")
        if cleaned not in result:
            result.append(cleaned)
    return tuple(result)


def normalize_manifest(value: Any) -> dict[str, Any]:
    """Validate and normalize a user-supplied skill manifest."""
    if isinstance(value, tuple):
        value = dict(value)
    if not isinstance(value, dict):
        _fail("Skill 必须是 JSON 对象")
    unknown = sorted(set(value) - MANIFEST_FIELDS)
    if unknown:
        _fail("Skill 含有不支持的字段: " + ", ".join(unknown))
    missing = sorted(MANIFEST_FIELDS - set(value))
    if missing:
        _fail("Skill 缺少字段: " + ", ".join(missing))
    if value.get("schema_version") != SCHEMA_VERSION:
        _fail(f"schema_version 必须为 {SCHEMA_VERSION}")

    skill_id = value.get("id")
    if not isinstance(skill_id, str) or not _ID_RE.fullmatch(skill_id):
        _fail("id 只能使用小写字母、数字、连字符或下划线，长度为 2 到 64")
    version = value.get("version")
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version.strip()):
        _fail("version 格式不正确")
    enabled = value.get("enabled")
    if not isinstance(enabled, bool):
        _fail("enabled 必须是 true 或 false")

    capabilities = value.get("capabilities")
    if not isinstance(capabilities, list) or not capabilities:
        _fail("capabilities 不能为空")
    seen: set[str] = set()
    for item in capabilities:
        if not isinstance(item, str) or item not in WORKFLOW_STAGES:
            _fail(f"capabilities 含有未知阶段: {str(item)[:60]}")
        if item in seen:
            _fail(f"capabilities 重复阶段: {item}")
        seen.add(item)

    return {
        "schema_version": SCHEMA_VERSION,
        "id": skill_id,
        "name": _text(value.get("name"), "name", limit=80),
        "version": version.strip(),
        "description": _text(
            value.get("description"), "description", limit=600, allow_empty=True
        ),
        "software_keys": list(_string_list(
            value.get("software_keys"), "software_keys",
            pattern=_KEY_RE, limit=20,
        )),
        "capabilities": [item for item in WORKFLOW_STAGES if item in seen],
        "enabled": enabled,
    }


def _registered(manifest: dict[str, Any]) -> RegisteredSkill:
    return RegisteredSkill(
        id=manifest["id"],
        name=manifest["name"],
        version=manifest["version"],
        description=manifest["description"],
        software_keys=tuple(manifest["software_keys"]),
        capabilities=tuple(manifest["capabilities"]),
        enabled=manifest["enabled"],
        manifest=manifest,
    )


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.prisma-skill-", dir=str(path.parent)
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


class SkillStore:
    """CRUD boundary for the local skill manifest folder."""

    def __init__(self, directory: Path | str | None = None):
        self.directory = Path(directory) if directory is not None else SKILLS_DIR

    def _path_for(self, skill_id: str) -> Path:
        if not isinstance(skill_id, str) or not _ID_RE.fullmatch(skill_id):
            _fail("非法的 Skill id")
        return self.directory / f"{skill_id}.json"

    def list(self) -> list[SkillDocument]:
        if not self.directory.exists():
            return []
        documents: list[SkillDocument] = []
        for path in sorted(self.directory.glob("*.json"), key=lambda item: item.name):
            try:
                manifest = normalize_manifest(json.loads(path.read_text(encoding="utf-8")))
                if manifest["id"] != path.stem:
                    _fail("id 必须与文件名一致")
                skill = _registered(manifest)
                documents.append(SkillDocument(path.name, skill))
            except SkillError as exc:
                documents.append(SkillDocument(path.name, None, str(exc)))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                documents.append(SkillDocument(path.name, None, f"无法读取 JSON: {exc}"))
        documents.sort(key=lambda item: (
            0 if item.valid and item.skill and item.skill.id in BUILT_IN_SKILL_IDS else 1,
            item.file_name,
        ))
        return documents

    def get(self, skill_id: str) -> RegisteredSkill:
        path = self._path_for(skill_id)
        if not path.is_file():
            _fail(f"未找到 Skill: {skill_id}", code="skill_not_found", status_code=404)
        try:
            manifest = normalize_manifest(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            _fail(f"Skill 文件无法读取: {exc}")
        if manifest["id"] != skill_id:
            _fail("Skill 文件的 id 与文件名不一致")
        skill = _registered(manifest)
        if not skill.enabled:
            _fail(f"Skill 已停用: {skill_id}", code="skill_disabled", status_code=409)
        return skill

    def save(self, value: Any, *, original_id: str = "") -> RegisteredSkill:
        manifest = normalize_manifest(value)
        path = self._path_for(manifest["id"])
        payload = json.dumps(
            manifest, ensure_ascii=False, sort_keys=True, indent=2
        ).encode("utf-8") + b"\n"
        _atomic_write(path, payload)

        old_id = str(original_id or "").strip()
        if old_id and old_id != manifest["id"]:
            old_path = self._path_for(old_id)
            if old_path != path and old_path.is_file():
                old_path.unlink()
        return _registered(manifest)

    def delete(self, skill_id: str) -> None:
        path = self._path_for(skill_id)
        if not path.is_file():
            _fail(f"未找到 Skill: {skill_id}", code="skill_not_found", status_code=404)
        path.unlink()

    def export(self, skill_id: str) -> dict:
        skill = self.get(skill_id)
        return {
            "ok": True,
            "id": skill.id,
            "manifest": dict(skill.manifest),
            "sha256": skill.sha256,
        }


def seed_default_skills(directory: Path | str) -> None:
    """Create the built-in manifests in a fresh skills directory."""
    base = Path(directory)
    base.mkdir(parents=True, exist_ok=True)
    defaults = (
        {
            "schema_version": 1,
            "id": "nusolsys-lmr-workflow",
            "name": "NUSOLSYS-LMR 全流程测试",
            "version": "1.0.0",
            "description": (
                "编排输入卡副本、测试剧本、结果表、配置快照、执行、诊断、"
                "回滚和审计；不修改源输入卡或项目根配置。"
            ),
            "software_keys": ["nusolsyslmr"],
            "capabilities": list(WORKFLOW_STAGES),
            "enabled": True,
        },
        {
            "schema_version": 1,
            "id": "relap5-test-workflow",
            "name": "RELAP5 全流程测试",
            "version": "1.0.0",
            "description": (
                "编排 RELAP5 测试副本、剧本、结果表、配置快照、执行、诊断、"
                "回滚和审计；不修改源输入卡或项目根配置。"
            ),
            "software_keys": ["relap5"],
            "capabilities": list(WORKFLOW_STAGES),
            "enabled": True,
        },
    )
    for manifest in defaults:
        path = base / f"{manifest['id']}.json"
        if not path.exists():
            _atomic_write(
                path,
                json.dumps(
                    manifest, ensure_ascii=False, sort_keys=True, indent=2
                ).encode("utf-8") + b"\n",
            )


def _store() -> SkillStore:
    return SkillStore(SKILLS_DIR)


def _project_software_key(project) -> str:
    if project is None:
        return ""
    if isinstance(project, str):
        return project.strip()
    if isinstance(project, dict):
        raw = project.get("software_key", "")
    else:
        raw = getattr(project, "software_key", "")
    return str(raw or "").strip()


def list_skills(project=None) -> dict:
    """Return management metadata. Absolute paths are never included."""
    software_key = _project_software_key(project) if project is not None else ""
    documents = _store().list()
    return {
        "ok": True,
        "skills": [item.to_dict(software_key) for item in documents],
        "stages": list(WORKFLOW_STAGES),
        "folder": "skills",
    }


def save_skill(payload: Any, *, original_id: str = "") -> dict:
    skill = _store().save(payload, original_id=original_id)
    return {
        "ok": True,
        "skill": skill.to_dict(),
        "skills": list_skills()["skills"],
    }


def delete_skill(skill_id: str) -> dict:
    _store().delete(skill_id)
    return {"ok": True, "skills": list_skills()["skills"]}


def export_skill(skill_id: str) -> dict:
    return _store().export(skill_id)


def import_skill(payload: Any, *, replace: bool = True) -> dict:
    normalized = normalize_manifest(payload)
    path = _store()._path_for(normalized["id"])
    if path.is_file() and not replace:
        _fail(
            f"Skill 已存在: {normalized['id']}",
            code="skill_exists",
            status_code=409,
        )
    return save_skill(dict(normalized))


def available_skills(project) -> list[RegisteredSkill]:
    software_key = _project_software_key(project)
    return [
        item.skill
        for item in _store().list()
        if item.valid and item.skill and item.skill.enabled
        and software_key in item.skill.software_keys
    ]


def default_skill_id(project) -> str:
    software_key = _project_software_key(project)
    skills = available_skills(project)
    preferred = DEFAULT_SKILL_IDS.get(software_key, "")
    if any(skill.id == preferred for skill in skills):
        return preferred
    return skills[0].id if skills else ""


def require_skill(project, skill_id: str = "") -> RegisteredSkill:
    resolved_id = str(skill_id or "").strip() or default_skill_id(project)
    if not resolved_id:
        _fail(
            "当前软件没有可用的 Skill",
            code="skill_not_found",
            status_code=404,
        )
    try:
        skill = _store().get(resolved_id)
    except SkillError as exc:
        if exc.code != "skill_not_found":
            raise
        _fail(
            f"未注册的 Skill: {resolved_id}",
            code="skill_not_found",
            status_code=404,
        )
    software_key = _project_software_key(project)
    if software_key not in skill.software_keys:
        raise SkillError(
            f"Skill {resolved_id} 不适用于当前软件: {software_key or '(empty)'}",
            code="skill_not_applicable",
            status_code=409,
        )
    return skill


def skill_capabilities(project) -> dict:
    skills = [skill.to_dict() for skill in available_skills(project)]
    return {
        "ok": True,
        "stage": "workflow",
        "default_skill_id": default_skill_id(project),
        "skills": skills,
        "stages": list(WORKFLOW_STAGES),
        "safety": {
            "server_registry_only": True,
            "read_only": True,
            "user_editable_skill_folder": True,
            "model_cannot_supply_paths": True,
            "model_cannot_read_skill_files": True,
            "model_cannot_modify_skill_files": True,
            "model_cannot_execute_skill_scripts": True,
            "source_inputs_read_only": True,
            "project_config_read_only": True,
            "requires_three_apply_approvals": True,
            "requires_execution_approval_each_run": True,
            "requires_hash_verification": True,
            "no_expected_value_invention": True,
        },
    }
