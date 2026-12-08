"""Controlled AI planning and creation of executable test scripts."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from ai.audit import AuditStore
from ai.config import AIConfig, load_ai_config
from ai.input_agent import AIAgentError
from ai.provider import OpenAICompatibleProvider, ProviderError
from api.script_wizard import (
    MAX_CASES,
    ScriptWizardError,
    build_cases,
    normalize_spec,
    wizard_defaults,
)
from common.input_deck_parser import search_input_file
from software import get_adapter, software_catalog


_AI_SCRIPT_LOCK = threading.RLock()
_SAFE_SUFFIX = ".xlsx"
_COUNT_RE = re.compile(r"(?:生成|创建|做|建)?\s*(\d{1,2})\s*个?\s*用例")
_REQUEST_PREFIX_RE = re.compile(
    r"^(?:请|帮我|麻烦)?\s*"
    r"(?:新增|创建|生成|做|建)(?:一个|一组)?(?:测试)?用例\s*[:：]?\s*"
)
_VALUE_ACTION = r"(?:依次|分别)?(?:改为|设置为|设为|为)"
_PREFIX_RE = re.compile(
    r"(?:用例)?前缀\s*[:：=为是]?\s*([A-Za-z][A-Za-z0-9_-]{0,19})"
)
_SCRIPT_RE = re.compile(
    r"(?:剧本(?:文件)?|输出(?:文件)?|保存(?:到|为)?)\s*[:：=为是]?\s*"
    r"([^\s，,；;]+\.xlsx)",
    re.IGNORECASE,
)
_RUN_DIR_RE = re.compile(
    r"运行目录(?:模板)?\s*[:：=为是]?\s*([^\s，,；;]+)"
)
_SOFTWARE_RE = re.compile(
    r"软件(?:类型)?\s*[:：=为是]?\s*([A-Za-z][A-Za-z0-9_-]*)"
)
_INPUT_ACTION_RE = re.compile(
    r"(?:输入卡|基于)\s*[:：=为是]?\s*([^\s，,；;]+)"
)
_CHECK_RE = re.compile(
    r"^(?:并)?(?:检查|校验)\s*(?P<target>\S+?)\s*"
    r"(?:的)?(?:期望值|结果)?\s*"
    r"(?:依次为|分别为|应为|等于|为)\s*(?P<values>.+)$"
)
_VARIABLE_PREFIX_RE = re.compile(
    r"^(?:变量|字段|定位)\s*[:：]?\s*(?P<target>\S+?)\s*"
    r"(?:的)?(?:新值|值)?\s*"
    rf"{_VALUE_ACTION}\s*(?P<values>.+)$"
)
_VARIABLE_ACTION_RE = re.compile(
    rf"^(?:把|将)\s*(?P<target>\S+?)\s*"
    r"(?:的)?(?:新值|值)?\s*"
    rf"{_VALUE_ACTION}\s*(?P<values>.+)$"
)
_VARIABLE_BARE_RE = re.compile(
    r"^(?P<target>\S+?)\s*(?:的)?(?:新值|值)?\s*"
    rf"{_VALUE_ACTION}\s*(?P<values>.+)$"
)


class ScriptAgentError(AIAgentError):
    """Raised when an AI script plan is invalid or unsafe."""


@dataclass(frozen=True)
class ScriptVariableIntent:
    target: str
    values: tuple[str, ...]
    card: str = ""
    reason: str = ""
    current_values: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "target": self.target,
            "values": list(self.values),
            "card": self.card,
            "reason": self.reason,
            "current_values": list(self.current_values),
        }


@dataclass(frozen=True)
class ScriptCheckIntent:
    target: str
    values: tuple[str, ...]
    evidence: str = ""
    source: str = "user_explicit"

    def to_dict(self) -> dict:
        return {
            "target": self.target,
            "values": list(self.values),
            "evidence": self.evidence,
            "source": self.source,
        }


@dataclass(frozen=True)
class ScriptPlan:
    spec: dict
    script_path: str
    overwrite: bool
    output_existed: bool
    variables: tuple[ScriptVariableIntent, ...] = field(default_factory=tuple)
    checks: tuple[ScriptCheckIntent, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)
    risk: str = "low"

    def to_dict(self) -> dict:
        return {
            "spec": self.spec,
            "script_path": self.script_path,
            "overwrite": self.overwrite,
            "output_existed": self.output_existed,
            "variables": [item.to_dict() for item in self.variables],
            "checks": [item.to_dict() for item in self.checks],
            "warnings": list(self.warnings),
            "risk": self.risk,
        }


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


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
    root = Path(project.root).resolve()
    return path.resolve().relative_to(root).as_posix()


def _positive_int(value: Any, label: str, default: int, maximum: int) -> int:
    raw = _text(value)
    if not raw:
        return default
    try:
        number = int(float(raw))
    except (TypeError, ValueError) as exc:
        raise ScriptAgentError(f"{label}必须是整数: {raw}", code="invalid_spec") from exc
    if number < 1 or number > maximum:
        raise ScriptAgentError(
            f"{label}必须在 1 ~ {maximum} 之间: {number}",
            code="invalid_spec",
        )
    return number


def _value_items(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [_text(item) for item in value]
    raw = _text(value)
    return [
        item.strip()
        for item in re.split(r"\s*[、,，]\s*|\s+", raw)
        if item.strip()
    ]


def _split_values(value: Any, count: int) -> tuple[str, ...]:
    values = _value_items(value)
    if len(values) != count:
        raise ScriptAgentError(
            f"变量或检查项必须提供 {count} 个按用例对应的值，实际为 {len(values)} 个",
            code="invalid_values",
            details={"expected": count, "actual": len(values)},
        )
    if any(not item for item in values):
        raise ScriptAgentError(
            "变量或检查值不能为空", code="invalid_values"
        )
    return tuple(values)


def _explicit_instruction_count(
    instruction: str,
    maximum: int,
) -> int | None:
    match = _COUNT_RE.search(instruction)
    if not match:
        return None
    number = int(match.group(1))
    if number < 1 or number > maximum:
        raise ScriptAgentError(
            f"用例数量必须在 1 ~ {maximum} 之间: {number}",
            code="invalid_spec",
        )
    return number


def _count_from_value_lists(raw: dict, maximum: int) -> int | None:
    lengths: list[tuple[str, int, int]] = []
    for section in ("variables", "checks"):
        items = raw.get(section)
        if not isinstance(items, list):
            continue
        for index, item in enumerate(items, 1):
            if not isinstance(item, dict):
                continue
            values = _value_items(item.get("values"))
            if values:
                lengths.append((section, index, len(values)))
    if not lengths:
        return None
    distinct = {length for _, _, length in lengths}
    if len(distinct) > 1:
        summary = "、".join(
            f"{section}[{index}]={length}"
            for section, index, length in lengths
        )
        raise ScriptAgentError(
            "变量和检查项的按用例值数量不一致，无法推导用例数量: "
            f"{summary}；请明确用例数量或补齐所有值列表",
            code="invalid_values",
            details={
                "value_lengths": [
                    {
                        "section": section,
                        "index": index,
                        "count": length,
                    }
                    for section, index, length in lengths
                ]
            },
        )
    count = distinct.pop()
    if count < 1 or count > maximum:
        raise ScriptAgentError(
            f"根据值列表推导的用例数量必须在 1 ~ {maximum} 之间: {count}",
            code="invalid_spec",
        )
    return count


def _resolve_case_count(
    raw: dict,
    *,
    instruction: str,
    default: int,
    maximum: int,
    infer_from_values: bool,
) -> int:
    if not infer_from_values:
        return _positive_int(raw.get("count"), "用例数量", default, maximum)

    explicit = _explicit_instruction_count(instruction, maximum)
    if explicit is not None:
        return explicit

    raw_count = _text(raw.get("count"))
    if raw_count:
        try:
            number = int(float(raw_count))
        except (TypeError, ValueError):
            number = None
        if number is not None:
            if number > maximum:
                raise ScriptAgentError(
                    f"用例数量必须在 1 ~ {maximum} 之间: {number}",
                    code="invalid_spec",
                )
            if number >= 1:
                return number

    inferred = _count_from_value_lists(raw, maximum)
    if inferred is not None:
        return inferred
    return _positive_int(raw.get("count"), "用例数量", default, maximum)


class ScriptGenerationAgent:
    def __init__(
        self,
        project,
        config: AIConfig | None = None,
        library=None,
    ):
        self.project = project
        self.config = config or load_ai_config()
        self.library = library
        self.audit = AuditStore(project.root)

    def capabilities(self) -> dict:
        defaults = wizard_defaults(self.project, self.library)
        return {
            "ok": True,
            "stage": "script-generation",
            "features": {
                "script_plan": True,
                "script_preview": True,
                "script_create": True,
                "script_rollback": True,
                "audit_trail": True,
                "model_structured_intent": True,
                "byok_runtime": True,
                "provider_connection_test": True,
            },
            "gateway": self.config.public_dict(),
            "limits": {
                "max_cases": MAX_CASES,
                "allowed_output_suffix": _SAFE_SUFFIX,
            },
            "software_options": defaults.get("software_options") or [],
            "input_cards": defaults.get("inputs") or [],
            "safety": {
                "requires_approval": True,
                "dry_run_before_create": True,
                "no_overwrite_by_default": True,
                "model_can_only_choose_candidates": True,
                "input_root": "inputs",
                "output_root": "project",
                "no_code_generation": True,
                "no_expected_value_invention": True,
            },
        }

    def _input_path(self, value: str) -> tuple[str, Path]:
        text = _text(value).replace("\\", "/")
        if text.lower().startswith("inputs/"):
            text = text[7:]
        candidate = Path(text)
        if not text or candidate.is_absolute() or ".." in candidate.parts:
            raise ScriptAgentError(
                "输入卡必须是当前项目 inputs 目录内的相对路径",
                code="invalid_input_card",
            )
        root = Path(self.project.root).resolve()
        inputs_root = (root / "inputs").resolve()
        path = (inputs_root / candidate).resolve()
        try:
            relative = path.relative_to(inputs_root)
        except ValueError as exc:
            raise ScriptAgentError(
                "输入卡路径越界", code="invalid_input_card"
            ) from exc
        if not path.is_file():
            raise ScriptAgentError(
                f"输入卡不存在: inputs/{relative.as_posix()}",
                code="input_not_found",
            )
        return relative.as_posix(), path

    def _script_path(
        self,
        value: Any,
        *,
        fallback: str = "data/ai_generated.xlsx",
    ) -> tuple[str, Path]:
        text = _text(value) or fallback
        candidate = Path(text.replace("\\", "/"))
        if candidate.is_absolute() or ".." in candidate.parts:
            raise ScriptAgentError(
                "剧本输出必须是当前项目内的相对路径",
                code="invalid_script_path",
            )
        if candidate.suffix.lower() != _SAFE_SUFFIX:
            raise ScriptAgentError(
                "AI 生成的剧本必须使用 .xlsx 扩展名",
                code="invalid_script_path",
            )
        root = Path(self.project.root).resolve()
        path = (root / candidate).resolve()
        try:
            relative = path.relative_to(root)
        except ValueError as exc:
            raise ScriptAgentError(
                "剧本输出路径越界", code="invalid_script_path"
            ) from exc
        if not relative.parts or relative.parts[0] == ".prisma":
            raise ScriptAgentError(
                "剧本不能写入平台内部目录", code="invalid_script_path"
            )
        return relative.as_posix(), path

    def _candidate_rows(self, input_cards: list[str]) -> list[dict]:
        candidates: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for card in input_cards:
            display, path = self._input_path(card)
            result = search_input_file(
                path,
                "",
                limit=min(1000, max(200, self.config.max_candidates * 2)),
                search_all=True,
                display_path=display,
            )
            if not result.get("ok"):
                continue
            for item in result.get("results") or []:
                target = _text(item.get("target"))
                key = (display, target)
                if not target or key in seen:
                    continue
                seen.add(key)
                candidates.append({**item, "card": display})
                if len(candidates) >= self.config.max_candidates:
                    return candidates
        return candidates

    def _resolve_variable(
        self,
        item: dict,
        *,
        default_card: str,
        count: int,
    ) -> ScriptVariableIntent:
        card = _text(item.get("card")) or default_card
        card, path = self._input_path(card)
        target = _text(item.get("target"))
        query = _text(item.get("query"))
        ordinal = item.get("ordinal")
        if not target and not query:
            raise ScriptAgentError(
                "变量项缺少 target 或 query", code="invalid_variable"
            )
        result = search_input_file(
            path,
            target or query,
            limit=1000,
            search_all=True,
            display_path=card,
        )
        if not result.get("ok"):
            raise ScriptAgentError(
                _text(result.get("error")) or "输入卡变量检索失败",
                code="input_search_failed",
            )
        matches = list(result.get("results") or [])
        if target:
            exact = [row for row in matches if _text(row.get("target")) == target]
            if len(exact) != 1:
                raise ScriptAgentError(
                    f"输入卡中不存在唯一的变量定位: {target}",
                    code="target_not_found",
                    details={"target": target, "card": card},
                )
            match = exact[0]
        else:
            if ordinal is not None:
                try:
                    selected = int(ordinal)
                except (TypeError, ValueError) as exc:
                    raise ScriptAgentError(
                        "变量序号必须是整数", code="invalid_variable"
                    ) from exc
                if selected < 1 or selected > len(matches):
                    raise ScriptAgentError(
                        f"变量序号越界: 第 {selected} 个，共匹配 {len(matches)} 个",
                        code="ordinal_out_of_range",
                    )
                match = matches[selected - 1]
            elif len(matches) == 1:
                match = matches[0]
            else:
                raise ScriptAgentError(
                    f"“{query}”匹配到多个变量，请补充精确 target 或序号",
                    code="ambiguous_candidate",
                    details={"candidates": matches[:12]},
                )
            target = _text(match.get("target"))
        values = _split_values(item.get("values"), count)
        current = _text(match.get("value"))
        return ScriptVariableIntent(
            target=target,
            values=values,
            card=card,
            reason=_text(item.get("reason")) or "AI 根据输入卡候选定位",
            current_values=tuple(current for _ in range(count)),
        )

    def _resolve_checks(
        self,
        items: list,
        *,
        count: int,
        instruction: str,
        require_evidence: bool,
    ) -> tuple[ScriptCheckIntent, ...]:
        checks: list[ScriptCheckIntent] = []
        seen: set[str] = set()
        for index, item in enumerate(items, 1):
            if not isinstance(item, dict):
                raise ScriptAgentError(
                    f"第 {index} 个检查项必须是对象", code="invalid_check"
                )
            target = _text(item.get("target") or item.get("keyword"))
            if not target or "\n" in target or len(target) > 200:
                raise ScriptAgentError(
                    f"第 {index} 个检查项缺少有效结果关键字",
                    code="invalid_check",
                )
            if target in seen:
                raise ScriptAgentError(
                    f"检查项重复: {target}", code="duplicate_check"
                )
            seen.add(target)
            values = _split_values(item.get("values"), count)
            evidence = _text(item.get("evidence"))
            if require_evidence:
                if not evidence or evidence not in instruction:
                    raise ScriptAgentError(
                        f"检查项 {target} 的期望值缺少用户原文依据",
                        code="unverified_expectation",
                    )
                if target not in evidence or any(value not in evidence for value in values):
                    raise ScriptAgentError(
                        f"检查项 {target} 的原文依据未同时包含关键字和全部期望值",
                        code="unverified_expectation",
                    )
            checks.append(ScriptCheckIntent(
                target=target,
                values=values,
                evidence=evidence,
                source="model_with_evidence" if require_evidence else "user_explicit",
            ))
        return tuple(checks)

    def _pick_input_card(
        self,
        requested: Any,
        *,
        defaults: dict,
        input_cards: list[str],
        instruction: str,
    ) -> str:
        if _text(requested):
            card, _ = self._input_path(_text(requested))
            if card not in input_cards:
                raise ScriptAgentError(
                    f"输入卡不在当前项目 inputs 候选列表中: {card}",
                    code="invalid_input_card",
                )
            return card
        for card in input_cards:
            if card in instruction or Path(card).name in instruction:
                return card
        default_card = _text(defaults.get("input_card"))
        if default_card in input_cards:
            return default_card
        if input_cards:
            return input_cards[0]
        raise ScriptAgentError(
            "当前项目 inputs 目录中没有可用于生成剧本的输入卡",
            code="input_not_found",
        )

    def _build_plan(
        self,
        raw: dict,
        *,
        instruction: str,
        defaults: dict,
        input_cards: list[str],
        source: str,
        script_path: str,
        overwrite: bool,
        explicit_checks: bool,
    ) -> tuple[ScriptPlan, list[dict], dict]:
        if not isinstance(raw, dict):
            raise ScriptAgentError(
                "剧本意图必须是对象", code="invalid_plan"
            )
        count = _resolve_case_count(
            raw,
            instruction=instruction,
            default=int(defaults.get("count") or 3),
            maximum=MAX_CASES,
            infer_from_values=source in {"openai_compatible", "rule_based"},
        )
        start = _positive_int(
            raw.get("start"),
            "起始编号",
            int(defaults.get("start") or 1),
            9999,
        )
        software_key = _text(raw.get("software_key")) or _text(
            defaults.get("software_key")
        )
        allowed_software = {
            _text(item.get("key"))
            for item in defaults.get("software_options") or []
            if item.get("available")
        }
        if software_key not in allowed_software:
            raise ScriptAgentError(
                f"软件不在可用候选列表中: {software_key}",
                code="invalid_software",
            )
        input_card = self._pick_input_card(
            raw.get("input_card"),
            defaults=defaults,
            input_cards=input_cards,
            instruction=instruction,
        )
        output_path, target = self._script_path(
            script_path or raw.get("script_path")
        )
        output_existed = target.is_file()
        if output_existed and not overwrite:
            raise ScriptAgentError(
                f"剧本文件已存在: {output_path}；如需覆盖必须显式勾选覆盖并重新规划",
                code="output_exists",
                details={"path": output_path},
                status_code=409,
            )

        raw_variables = raw.get("variables")
        if not isinstance(raw_variables, list) or not raw_variables:
            raise ScriptAgentError(
                "AI 剧本至少需要一个输入卡变量变化",
                code="no_variables",
            )
        variables: list[ScriptVariableIntent] = []
        seen: set[tuple[str, str]] = set()
        for index, item in enumerate(raw_variables, 1):
            if not isinstance(item, dict):
                raise ScriptAgentError(
                    f"第 {index} 个变量项必须是对象", code="invalid_variable"
                )
            variable = self._resolve_variable(
                item,
                default_card=input_card,
                count=count,
            )
            key = (variable.card, variable.target)
            if key in seen:
                raise ScriptAgentError(
                    f"变量定位重复: {variable.card}/{variable.target}",
                    code="duplicate_target",
                )
            seen.add(key)
            variables.append(variable)

        raw_checks = raw.get("checks") or []
        if not isinstance(raw_checks, list):
            raise ScriptAgentError(
                "checks 必须是数组", code="invalid_check"
            )
        checks = self._resolve_checks(
            raw_checks,
            count=count,
            instruction=instruction,
            require_evidence=source == "openai_compatible" and not explicit_checks,
        )

        spec = {
            "software_key": software_key,
            "executable": _text(raw.get("executable"))
            or _text(defaults.get("executable")),
            "input_card": input_card,
            "output": _text(raw.get("output"))
            or _text(defaults.get("output")),
            "timeout": raw.get("timeout") or defaults.get("timeout"),
            "prefix": _text(raw.get("prefix")) or "AI",
            "count": count,
            "start": start,
            "run_dir_template": _text(raw.get("run_dir_template"))
            or _text(defaults.get("run_dir_template"))
            or "test_cases/{case}",
            "variables": [
                {
                    "target": item.target,
                    "card": item.card,
                    "values": list(item.values),
                }
                for item in variables
            ],
            "checks": [
                {"target": item.target, "values": list(item.values)}
                for item in checks
            ],
        }
        try:
            normalized = normalize_spec(spec, self.project, self.library)
            cases = build_cases(normalized, self.project, self.library)
        except ScriptWizardError as exc:
            raise ScriptAgentError(str(exc), code="invalid_spec") from exc

        warnings: list[str] = []
        if output_existed:
            warnings.append("目标剧本已存在；创建时将替换原文件，并保留可回滚快照")
        if count > 20:
            warnings.append(f"本次将生成 {count} 个用例，请确认运行耗时和磁盘占用")
        if len(variables) > 4:
            warnings.append(f"本次包含 {len(variables)} 个变量矩阵，请逐项核对")
        if checks:
            warnings.append("检查期望值来自用户明确输入，请确认基线和容差符合测试要求")
        risk = "low"
        if overwrite or count > 30 or len(variables) > 4 or len(checks) > 2:
            risk = "high"
        elif count > 10 or len(variables) > 2 or checks:
            risk = "medium"
        plan = ScriptPlan(
            spec=normalized,
            script_path=output_path,
            overwrite=bool(overwrite),
            output_existed=output_existed,
            variables=tuple(variables),
            checks=checks,
            warnings=tuple(warnings),
            risk=risk,
        )
        provider_info = {
            "name": source,
            "model": self.config.model if source == "openai_compatible" else "",
        }
        return plan, cases, provider_info

    def _rule_intent(
        self,
        instruction: str,
        *,
        defaults: dict,
        input_cards: list[str],
    ) -> dict:
        if not instruction:
            raise ScriptAgentError(
                "请描述要生成的测试剧本", code="instruction_required"
            )
        count_match = _COUNT_RE.search(instruction)
        prefix_match = _PREFIX_RE.search(instruction)
        script_match = _SCRIPT_RE.search(instruction)
        run_dir_match = _RUN_DIR_RE.search(instruction)
        software_match = _SOFTWARE_RE.search(instruction)
        input_match = _INPUT_ACTION_RE.search(instruction)
        input_card = ""
        if input_match:
            candidate = input_match.group(1)
            for card in input_cards:
                if candidate in {card, f"inputs/{card}", Path(card).name}:
                    input_card = card
                    break
        if not input_card:
            input_card = self._pick_input_card(
                "",
                defaults=defaults,
                input_cards=input_cards,
                instruction=instruction,
            )

        variables: list[dict] = []
        checks: list[dict] = []
        for raw_clause in re.split(
            r"[；;\n。]+|(?<=个用例)[，,](?=\s*(?:变量|把|将|检查|校验))",
            instruction,
        ):
            clause = _REQUEST_PREFIX_RE.sub("", raw_clause.strip(" \t，,"))
            if not clause:
                continue
            check_match = _CHECK_RE.match(clause)
            if check_match:
                checks.append({
                    "target": check_match.group("target"),
                    "values": check_match.group("values"),
                    "evidence": clause,
                })
                continue
            match = (
                _VARIABLE_PREFIX_RE.match(clause)
                or _VARIABLE_ACTION_RE.match(clause)
                or _VARIABLE_BARE_RE.match(clause)
            )
            if match:
                variables.append({
                    "target": match.group("target"),
                    "card": input_card,
                    "values": match.group("values"),
                    "reason": "规则规划器从明确变量定位中解析",
                })
        if not variables:
            raise ScriptAgentError(
                "未能从描述中识别变量变化。示例：变量 L2:2@2 的值依次为 1、2、3",
                code="instruction_not_understood",
            )
        return {
            "software_key": (
                software_match.group(1)
                if software_match
                else defaults.get("software_key")
            ),
            "input_card": input_card,
            "script_path": (
                script_match.group(1)
                if script_match
                else "data/ai_generated.xlsx"
            ),
            "prefix": prefix_match.group(1) if prefix_match else "AI",
            "count": int(count_match.group(1)) if count_match else None,
            "start": 1,
            "run_dir_template": (
                run_dir_match.group(1)
                if run_dir_match
                else defaults.get("run_dir_template")
            ),
            "variables": variables,
            "checks": checks,
        }

    def _model_intent(
        self,
        instruction: str,
        *,
        defaults: dict,
        input_cards: list[str],
    ) -> dict:
        if not self.config.model_ready:
            raise ScriptAgentError(
                "模型网关未配置完整，请设置 base_url 与 model",
                code="provider_not_ready",
                status_code=503,
            )
        candidates = self._candidate_rows(input_cards)
        if not candidates:
            raise ScriptAgentError(
                "输入卡中没有可供模型选择的变量候选",
                code="no_candidate",
            )
        provider = OpenAICompatibleProvider(self.config)
        try:
            raw = provider.plan_script(
                instruction=instruction,
                project_id=self.project.id,
                software_options=[
                    {
                        "key": item.get("key"),
                        "display_name": item.get("display_name"),
                        "executable": item.get("executable"),
                        "input_card": item.get("input_card"),
                        "output": item.get("output"),
                        "timeout": item.get("timeout"),
                    }
                    for item in defaults.get("software_options") or []
                    if item.get("available")
                ],
                input_cards=input_cards,
                candidates=candidates,
                defaults={
                    "software_key": defaults.get("software_key"),
                    "input_card": defaults.get("input_card"),
                    "output": defaults.get("output"),
                    "timeout": defaults.get("timeout"),
                    "run_dir_template": defaults.get("run_dir_template"),
                },
            )
        except ProviderError as exc:
            raise ScriptAgentError(
                str(exc), code="provider_error", status_code=502
            ) from exc
        allowed = {
            (row["card"], row["target"])
            for row in candidates
        }
        variables = raw.get("variables")
        if not isinstance(variables, list):
            raise ScriptAgentError(
                "模型返回的 variables 必须是数组",
                code="invalid_model_plan",
            )
        for item in variables:
            if not isinstance(item, dict):
                raise ScriptAgentError(
                    "模型返回了无效变量项", code="invalid_model_plan"
                )
            key = (_text(item.get("card")), _text(item.get("target")))
            if key not in allowed:
                raise ScriptAgentError(
                    f"模型选择了候选列表之外的变量定位: {key[0]}/{key[1]}",
                    code="invalid_model_target",
                )
        return raw

    def plan(
        self,
        *,
        instruction: str = "",
        intent: dict | None = None,
        script_path: str = "",
        overwrite: bool = False,
        software_key: str = "",
        input_card: str = "",
    ) -> dict:
        instruction = _text(instruction)
        defaults = wizard_defaults(self.project, self.library)
        input_cards = list(defaults.get("inputs") or [])
        if not input_cards:
            raise ScriptAgentError(
                "当前项目 inputs 目录中没有可用于生成剧本的输入卡",
                code="input_not_found",
            )
        if intent is not None:
            if not isinstance(intent, dict):
                raise ScriptAgentError(
                    "intent 必须是对象", code="invalid_plan"
                )
            source = "explicit"
            raw = intent
        elif self.config.active_provider == "openai_compatible":
            source = "openai_compatible"
            raw = self._model_intent(
                instruction,
                defaults=defaults,
                input_cards=input_cards,
            )
        else:
            source = "rule_based"
            raw = self._rule_intent(
                instruction,
                defaults=defaults,
                input_cards=input_cards,
            )
        if _text(software_key) or _text(input_card):
            raw = dict(raw)
            if _text(software_key):
                raw["software_key"] = _text(software_key)
            if _text(input_card):
                raw["input_card"] = _text(input_card)
        plan, cases, provider_info = self._build_plan(
            raw,
            instruction=instruction,
            defaults=defaults,
            input_cards=input_cards,
            source=source,
            script_path=script_path,
            overwrite=overwrite,
            explicit_checks=intent is not None,
        )
        target = (Path(self.project.root) / plan.script_path).resolve()
        base_bytes = target.read_bytes() if plan.output_existed else b""
        base_hash = _sha256(base_bytes) if plan.output_existed else ""
        step_count = sum(len(case.get("rows") or []) for case in cases)
        cases_hash = _sha256(
            json.dumps(
                cases, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        )
        plan_payload = {
            "summary": {
                "case_count": len(cases),
                "step_count": step_count,
                "variable_count": len(plan.variables),
                "check_count": len(plan.checks),
                "software_key": plan.spec.get("software_key"),
                "input_card": plan.spec.get("input_card"),
                "output": plan.spec.get("output"),
                "script_path": plan.script_path,
                "executable": plan.spec.get("executable"),
                "timeout": plan.spec.get("timeout"),
                "risk": plan.risk,
                "overwrite": plan.overwrite,
                "output_existed": plan.output_existed,
            },
            "intent": plan.to_dict(),
            "cases": cases,
            "cases_sha256": cases_hash,
            "warnings": list(plan.warnings),
            "requires_approval": True,
        }
        session = self.audit.create(
            project_id=self.project.id,
            path=plan.script_path,
            instruction=instruction,
            provider=provider_info,
            base_sha256=base_hash,
            base_size=len(base_bytes),
            snapshot_bytes=base_bytes,
            snapshot_suffix=_SAFE_SUFFIX,
            plan=plan_payload,
        )
        return {
            "ok": True,
            "session_id": session["session_id"],
            "status": session["status"],
            "provider": provider_info,
            "plan": plan_payload,
            "created_at": session["created_at"],
        }

    def _load_session(self, session_id: str) -> dict:
        try:
            return self.audit.read(session_id)
        except FileNotFoundError as exc:
            raise ScriptAgentError(
                str(exc), code="session_not_found", status_code=404
            ) from exc
        except ValueError as exc:
            raise ScriptAgentError(
                str(exc), code="invalid_session"
            ) from exc

    def _session_target(self, session: dict) -> tuple[str, Path]:
        return self._script_path(session.get("path"), fallback="")

    def _check_target_state(self, session: dict, target: Path) -> None:
        plan = session.get("plan") or {}
        intent = plan.get("intent") or {}
        existed = bool(intent.get("output_existed"))
        if not existed:
            if target.exists():
                raise ScriptAgentError(
                    "计划生成后目标剧本已被其他操作创建，请重新规划",
                    code="stale_plan",
                    status_code=409,
                )
            return
        if not target.is_file():
            raise ScriptAgentError(
                "计划对应的原剧本已不存在，请重新规划",
                code="stale_plan",
                status_code=409,
            )
        if _sha256(target.read_bytes()) != session.get("base_sha256"):
            raise ScriptAgentError(
                "原剧本在计划生成后已被修改，请重新规划",
                code="stale_plan",
                status_code=409,
            )

    def _rebuild_cases(self, session: dict) -> list[dict]:
        plan = session.get("plan") or {}
        spec = (plan.get("intent") or {}).get("spec") or {}
        try:
            cases = build_cases(spec, self.project, self.library)
        except ScriptWizardError as exc:
            raise ScriptAgentError(
                str(exc), code="invalid_spec"
            ) from exc
        digest = _sha256(
            json.dumps(
                cases, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        )
        if digest != plan.get("cases_sha256"):
            raise ScriptAgentError(
                "当前软件库或剧本规格已变化，预览结果与计划不一致，请重新规划",
                code="stale_plan",
                status_code=409,
            )
        return cases

    def preview(self, session_id: str) -> dict:
        session = self._load_session(session_id)
        if session.get("status") != "pending_approval":
            raise ScriptAgentError(
                f"当前会话状态不允许预览: {session.get('status')}",
                code="invalid_status",
                status_code=409,
            )
        _, target = self._session_target(session)
        self._check_target_state(session, target)
        cases = self._rebuild_cases(session)
        plan = session.get("plan") or {}
        self.audit.append_event(session_id, "previewed", "已重新执行剧本 dry-run")
        return {
            "ok": True,
            "session_id": session_id,
            "status": "pending_approval",
            "summary": plan.get("summary") or {},
            "intent": plan.get("intent") or {},
            "cases": cases,
            "warnings": plan.get("warnings") or [],
        }

    def _save_cases(self, target: Path, cases: list[dict]) -> None:
        from api.server import save_script

        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{target.stem}.prisma-ai-",
            suffix=_SAFE_SUFFIX,
            dir=str(target.parent),
        )
        os.close(fd)
        temporary = Path(temporary_name)
        try:
            result = save_script(temporary, cases, self.project.root)
            if not result.get("ok"):
                raise ScriptAgentError(
                    _text(result.get("error")) or "生成剧本失败",
                    code="create_failed",
                )
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)

    def _verify_workbook(self, target: Path, cases: list[dict]) -> None:
        workbook = load_workbook(target, read_only=True, data_only=True)
        try:
            if "testcase" not in workbook.sheetnames:
                raise ScriptAgentError(
                    "生成的工作簿缺少 testcase 工作表",
                    code="post_verify_failed",
                    status_code=500,
                )
            sheet = workbook["testcase"]
            expected: list[list[str]] = [
                ["编号", "运行目录", "action", "object",
                 "参数1", "参数2", "参数3", "参数4"]
            ]
            for case in cases:
                for index, row in enumerate(case.get("rows") or []):
                    expected.append([
                        str(case.get("no") or "") if index == 0 else "",
                        *[str(value) for value in row],
                    ])
            actual = [
                ["" if value is None else str(value) for value in row]
                for row in sheet.iter_rows(values_only=True)
            ]
            if actual[:len(expected)] != expected:
                raise ScriptAgentError(
                    "写回后复核失败：工作簿内容与计划不一致",
                    code="post_verify_failed",
                    status_code=500,
                )
        finally:
            workbook.close()

    def create(self, session_id: str, *, approved: bool) -> dict:
        if approved is not True:
            raise ScriptAgentError(
                "创建剧本必须显式审批", code="approval_required"
            )
        session = self._load_session(session_id)
        if session.get("status") != "pending_approval":
            raise ScriptAgentError(
                f"当前会话状态不允许创建: {session.get('status')}",
                code="invalid_status",
                status_code=409,
            )
        output_path, target = self._session_target(session)
        plan = session.get("plan") or {}
        intent = plan.get("intent") or {}
        if intent.get("output_existed") and not intent.get("overwrite"):
            raise ScriptAgentError(
                "目标剧本已存在，且计划未包含覆盖审批",
                code="overwrite_required",
            )
        with _AI_SCRIPT_LOCK:
            self._check_target_state(session, target)
            cases = self._rebuild_cases(session)
            try:
                self._save_cases(target, cases)
                self._verify_workbook(target, cases)
            except Exception as exc:
                try:
                    if intent.get("output_existed"):
                        snapshot = self.audit.snapshot_path(session)
                        _atomic_write(target, snapshot.read_bytes())
                    else:
                        target.unlink(missing_ok=True)
                except Exception as rollback_exc:
                    self.audit.append_event(
                        session_id,
                        "auto_rollback_failed",
                        f"生成失败后恢复原文件失败: {rollback_exc}",
                    )
                    raise ScriptAgentError(
                        f"生成剧本失败，且自动恢复原文件失败: {rollback_exc}",
                        code="post_verify_failed",
                        status_code=500,
                    ) from exc
                self.audit.append_event(
                    session_id,
                    "auto_rolled_back",
                    f"生成后复核失败: {exc}",
                )
                raise ScriptAgentError(
                    f"生成后复核失败，已自动恢复原文件: {exc}",
                    code="post_verify_failed",
                    status_code=500,
                ) from exc
            applied_hash = _sha256(target.read_bytes())
            summary = plan.get("summary") or {}
            updated = self.audit.update(
                session_id,
                status="created",
                applied_sha256=applied_hash,
                result={
                    "path": output_path,
                    "case_count": len(cases),
                    "step_count": summary.get("step_count"),
                    "applied_sha256": applied_hash,
                },
            )
            self.audit.append_event(
                session_id, "created", "用户审批后已生成测试剧本"
            )
        return {
            "ok": True,
            "session_id": session_id,
            "status": "created",
            "path": output_path,
            "case_count": len(cases),
            "step_count": summary.get("step_count"),
            "applied_sha256": applied_hash,
            "updated_at": updated["updated_at"],
        }

    def rollback(self, session_id: str, *, approved: bool) -> dict:
        if approved is not True:
            raise ScriptAgentError(
                "回滚剧本必须显式审批", code="approval_required"
            )
        session = self._load_session(session_id)
        if session.get("status") != "created":
            raise ScriptAgentError(
                f"当前会话状态不允许回滚: {session.get('status')}",
                code="invalid_status",
                status_code=409,
            )
        _, target = self._session_target(session)
        intent = (session.get("plan") or {}).get("intent") or {}
        with _AI_SCRIPT_LOCK:
            if not target.is_file():
                raise ScriptAgentError(
                    "AI 生成的剧本已不存在", code="script_not_found"
                )
            if _sha256(target.read_bytes()) != session.get("applied_sha256"):
                raise ScriptAgentError(
                    "剧本在 AI 生成后又被修改，不能自动回滚",
                    code="stale_rollback",
                    status_code=409,
                )
            if intent.get("output_existed"):
                snapshot = self.audit.snapshot_path(session)
                _atomic_write(target, snapshot.read_bytes())
            else:
                target.unlink()
            updated = self.audit.update(session_id, status="rolled_back")
            self.audit.append_event(
                session_id, "rolled_back", "已恢复生成前的剧本状态"
            )
        return {
            "ok": True,
            "session_id": session_id,
            "status": "rolled_back",
            "path": session.get("path"),
            "updated_at": updated["updated_at"],
        }

    def audit_payload(self, session_id: str) -> dict:
        return {"ok": True, **self._load_session(session_id)}


def _new_agent(project, library=None) -> ScriptGenerationAgent:
    return ScriptGenerationAgent(project, library=library)


def script_capabilities(project, library=None) -> dict:
    return _new_agent(project, library).capabilities()


def plan_script_generation(
    project,
    *,
    instruction: str = "",
    intent: dict | None = None,
    script_path: str = "",
    overwrite: bool = False,
    software_key: str = "",
    input_card: str = "",
    library=None,
) -> dict:
    return _new_agent(project, library).plan(
        instruction=instruction,
        intent=intent,
        script_path=script_path,
        overwrite=overwrite,
        software_key=software_key,
        input_card=input_card,
    )


def preview_script_generation(project, session_id: str, library=None) -> dict:
    return _new_agent(project, library).preview(session_id)


def create_script_generation(
    project,
    session_id: str,
    *,
    approved: bool,
    library=None,
) -> dict:
    return _new_agent(project, library).create(session_id, approved=approved)


def rollback_script_generation(
    project,
    session_id: str,
    *,
    approved: bool,
    library=None,
) -> dict:
    return _new_agent(project, library).rollback(session_id, approved=approved)


def script_audit(project, session_id: str, library=None) -> dict:
    return _new_agent(project, library).audit_payload(session_id)
