"""Model gateway and deterministic instruction parsing."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from ai.config import AIConfig
from ai.model_ledger import estimate_tokens, normalize_usage, record_model_call
from ai.text_safety import clean_model_content, extract_json_object


class ProviderError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "provider_request_failed",
        status_code: int = 502,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "ok": False,
            "error": str(self),
            "code": self.code,
        }
        if self.details:
            payload["details"] = self.details
        return payload


class InstructionError(ValueError):
    pass


@dataclass(frozen=True)
class EditRequest:
    instruction: str
    query: str
    new_value: str
    target: str = ""
    ordinal: int | None = None


@dataclass(frozen=True)
class ModelEdit:
    target: str
    new_value: str
    reason: str = ""


_ACTION_RE = re.compile(
    r"(?:设置为|修改为|调整为|更改为|改为|改成|设为|设成|换为|换成|"
    r"变成|变为|调整|修改|更改|设置)"
)
_ORDINAL_RE = re.compile(r"第\s*([一二三四五六七八九十两\d]+)\s*(?:个|项|字段|列|值)")
_TARGET_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:L\d+:\d+@\d+|[SJ]\d+:\d+@\d+:[^\s,，;；]+|"
    r"\d{3,8}:[^\s:，,;；]+:\d+@\d+)"
)
_SPLIT_RE = re.compile(r"(?:\r?\n|[;；]|，(?=\s*(?:把|将|请|帮我)))")
_ORDINAL_VALUES = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}


def _ordinal_value(raw: str) -> int:
    text = str(raw or "").strip()
    if text.isdigit():
        return int(text)
    if text in _ORDINAL_VALUES:
        return _ORDINAL_VALUES[text]
    if text.startswith("十") and len(text) == 2:
        return 10 + _ORDINAL_VALUES.get(text[1], 0)
    if text.endswith("十") and len(text) == 2:
        return _ORDINAL_VALUES.get(text[0], 0) * 10
    if "十" in text:
        left, right = text.split("十", 1)
        return (
            _ORDINAL_VALUES.get(left, 0) * 10
            + _ORDINAL_VALUES.get(right, 0)
        )
    raise InstructionError(f"无法识别序号: {text}")


def _clean_query(prefix: str, target: str, ordinal_match: re.Match | None) -> str:
    query = prefix
    if target:
        query = query.replace(target, " ")
    if ordinal_match:
        query = query[:ordinal_match.start()] + " " + query[ordinal_match.end():]
    query = re.sub(r"^(?:请|麻烦|帮我|把|将)\s*", "", query.strip())
    query = re.sub(r"(?:中|里|内)?的\s*$", "", query.strip())
    query = re.sub(r"(?:的)?\s*(?:值|字段|参数|变量|数据)\s*$", "", query)
    query = query.strip(" ，,。:：\t")
    return query


def parse_edit_requests(instruction: str) -> list[EditRequest]:
    text = str(instruction or "").strip()
    if not text:
        raise InstructionError("修改要求不能为空")
    segments = [item.strip() for item in _SPLIT_RE.split(text) if item.strip()]
    requests: list[EditRequest] = []
    for segment in segments:
        action = _ACTION_RE.search(segment)
        if not action:
            raise InstructionError(
                "无法识别修改动作，请使用“改为”“设置为”等明确表述"
            )
        prefix = segment[:action.start()].strip()
        new_value = segment[action.end():].strip()
        new_value = new_value.strip().strip("“”\"'")
        new_value = re.sub(r"。[ \t]*$", "", new_value).strip()
        if not new_value:
            raise InstructionError("缺少修改后的值")
        if "\n" in new_value or "\r" in new_value:
            raise InstructionError("单个修改值不能包含换行")

        target_match = _TARGET_RE.search(prefix) or _TARGET_RE.search(segment)
        target = target_match.group(0) if target_match else ""
        ordinal_match = _ORDINAL_RE.search(prefix)
        ordinal = (
            _ordinal_value(ordinal_match.group(1)) if ordinal_match else None
        )
        query = _clean_query(prefix, target, ordinal_match)
        if not target and not query:
            raise InstructionError("无法识别要修改的字段，请补充字段描述或精确变量定位")
        requests.append(EditRequest(
            instruction=segment,
            query=query,
            new_value=new_value,
            target=target,
            ordinal=ordinal,
        ))
    return requests


def _extract_json_object(content: str) -> dict:
    try:
        return extract_json_object(content)
    except ValueError as exc:
        raise ProviderError(
            str(exc),
            code="invalid_model_json",
        ) from exc


def _serialized_chars(value: Any) -> int:
    try:
        text = json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError):
        text = str(value)
    return len(text)


def _default_ledger_path(config: AIConfig) -> Path | None:
    explicit = str(os.environ.get("PRISMA_AI_LEDGER_PATH") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    raw = str(config.config_path or "").strip()
    if not raw:
        return None
    config_path = Path(raw).expanduser().resolve()
    root = (
        config_path.parent.parent
        if config_path.parent.name.lower() == "config"
        else config_path.parent
    )
    return root / ".prisma" / "ai" / "model_calls.jsonl"


class OpenAICompatibleProvider:
    def __init__(
        self,
        config: AIConfig,
        *,
        ledger_path: str | Path | None = None,
    ):
        self.config = config
        self.ledger_path = (
            Path(ledger_path).expanduser()
            if ledger_path is not None
            else _default_ledger_path(config)
        )

    @property
    def endpoint(self) -> str:
        base = self.config.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return base + "/chat/completions"

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        max_tokens: int | None = None,
        scenario: str = "unknown",
        session_id: str = "",
        turn_id: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Call an OpenAI-compatible chat endpoint with optional tools."""
        if not isinstance(messages, list) or not messages:
            raise ProviderError(
                "模型消息不能为空",
                code="invalid_model_messages",
                status_code=400,
            )
        started = time.monotonic()
        input_chars = _serialized_chars({
            "messages": messages,
            "tools": tools or [],
        })
        input_token_estimate = estimate_tokens(json.dumps(
            {"messages": messages, "tools": tools or []},
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        ))

        def record_call(
            *,
            ok: bool,
            result: dict[str, Any] | None = None,
            error_code: str = "",
        ) -> None:
            result = result or {}
            content = str(result.get("content") or "")
            tool_calls = result.get("tool_calls") or []
            output_payload = {
                "content": content,
                "tool_calls": tool_calls,
            }
            output_chars = _serialized_chars(output_payload)
            usage = normalize_usage(result.get("usage"))
            token_source = "provider" if usage else "estimated"
            if not usage:
                usage = {
                    "input_tokens": input_token_estimate,
                    "output_tokens": (
                        estimate_tokens(json.dumps(
                            output_payload,
                            ensure_ascii=False,
                            separators=(",", ":"),
                            default=str,
                        ))
                        if ok
                        else 0
                    ),
                }
                usage["total_tokens"] = (
                    usage["input_tokens"] + usage["output_tokens"]
                )
            record_model_call(self.ledger_path, {
                "scenario": scenario,
                "provider": self.config.active_provider,
                "model": self.config.model,
                "session_id": session_id,
                "turn_id": turn_id,
                "input_chars": input_chars,
                "output_chars": output_chars,
                "input_tokens": usage.get("input_tokens", 0),
                "output_tokens": usage.get("output_tokens", 0),
                "total_tokens": usage.get("total_tokens", 0),
                "token_source": token_source,
                "duration_ms": round((time.monotonic() - started) * 1000),
                "ok": ok,
                "error_code": "" if ok else error_code,
                "tool_call_count": (
                    len(tool_calls) if isinstance(tool_calls, list) else 0
                ),
            })

        payload: dict[str, Any] = {
            "model": self.config.model,
            "temperature": 0,
            "messages": messages,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        request = urllib.request.Request(
            self.endpoint, data=body, headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self.config.timeout_sec
            ) as response:
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:500]
            finally:
                exc.close()
            code = (
                "provider_auth_failed"
                if exc.code in {401, 403}
                else "provider_rate_limited"
                if exc.code == 429
                else "provider_http_error"
            )
            error = ProviderError(
                f"模型接口返回 HTTP {exc.code}: {detail or exc.reason}",
                code=code,
                status_code=(
                    exc.code if exc.code in {401, 403, 429} else 502
                ),
                details={"upstream_status": exc.code},
            )
            record_call(ok=False, error_code=error.code)
            raise error from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            timeout_failure = isinstance(exc, TimeoutError) or isinstance(
                getattr(exc, "reason", None),
                TimeoutError,
            )
            error = ProviderError(
                f"无法连接模型接口: {exc}",
                code=(
                    "provider_timeout"
                    if timeout_failure
                    else "provider_connection_failed"
                ),
                status_code=504 if timeout_failure else 502,
            )
            record_call(ok=False, error_code=error.code)
            raise error from exc

        try:
            response_payload = json.loads(raw)
            choice = response_payload["choices"][0]
            message = choice["message"]
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
            error = ProviderError(
                "模型接口响应格式不符合 OpenAI Chat 兼容格式",
                code="provider_response_invalid",
            )
            record_call(ok=False, error_code=error.code)
            raise error from exc
        if not isinstance(message, dict):
            error = ProviderError(
                "模型返回的消息格式无效",
                code="provider_response_invalid",
            )
            record_call(ok=False, error_code=error.code)
            raise error

        content = message.get("content") or ""
        if isinstance(content, list):
            content = "".join(
                str(item.get("text") or "")
                for item in content
                if isinstance(item, dict)
            )
        if not isinstance(content, str):
            error = ProviderError(
                "模型返回内容不是文本",
                code="provider_response_invalid",
            )
            record_call(ok=False, error_code=error.code)
            raise error
        content = clean_model_content(content)

        tool_calls: list[dict[str, Any]] = []
        raw_calls = message.get("tool_calls") or []
        if not isinstance(raw_calls, list):
            raw_calls = []
        for raw_call in raw_calls:
            if not isinstance(raw_call, dict):
                continue
            function = raw_call.get("function")
            if not isinstance(function, dict):
                continue
            name = str(function.get("name") or "").strip()
            if not name:
                continue
            raw_arguments = function.get("arguments")
            arguments: dict[str, Any] = {}
            arguments_error = ""
            if isinstance(raw_arguments, dict):
                arguments = raw_arguments
            elif isinstance(raw_arguments, str) and raw_arguments.strip():
                try:
                    parsed_arguments = json.loads(raw_arguments)
                except json.JSONDecodeError as exc:
                    arguments_error = f"工具参数不是有效 JSON: {exc}"
                else:
                    if isinstance(parsed_arguments, dict):
                        arguments = parsed_arguments
                    else:
                        arguments_error = "工具参数必须是 JSON 对象"
            elif raw_arguments not in (None, ""):
                arguments_error = "工具参数必须是 JSON 对象"
            tool_calls.append({
                "id": str(raw_call.get("id") or f"call-{uuid4().hex[:12]}"),
                "name": name,
                "arguments": arguments,
                "arguments_json": (
                    raw_arguments
                    if isinstance(raw_arguments, str)
                    else json.dumps(arguments, ensure_ascii=False)
                ),
                "arguments_error": arguments_error,
            })

        result = {
            "content": content,
            "tool_calls": tool_calls,
            "finish_reason": str(choice.get("finish_reason") or ""),
            "usage": normalize_usage(response_payload.get("usage")),
        }
        record_call(ok=True, result=result)
        return result

    def _chat_content(
        self,
        *,
        system_prompt: str,
        user_payload: dict[str, Any],
        max_tokens: int | None = None,
        scenario: str = "unknown",
        session_id: str = "",
        turn_id: str = "",
    ) -> str:
        result = self.chat(
            [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": json.dumps(
                        user_payload, ensure_ascii=False, separators=(",", ":")
                    ),
                },
            ],
            max_tokens=max_tokens,
            scenario=scenario,
            session_id=session_id,
            turn_id=turn_id,
        )
        content = str(result.get("content") or "")
        if not content and result.get("tool_calls"):
            raise ProviderError(
                "模型意外返回了工具调用，但当前请求未提供工具",
                code="unexpected_tool_call",
            )
        return content

    def _chat_json(
        self,
        *,
        system_prompt: str,
        user_payload: dict[str, Any],
        scenario: str = "unknown",
        session_id: str = "",
        turn_id: str = "",
    ) -> dict:
        content = self._chat_content(
            system_prompt=system_prompt,
            user_payload=user_payload,
            scenario=scenario,
            session_id=session_id,
            turn_id=turn_id,
        )
        return _extract_json_object(content)

    def test_connection(
        self,
        *,
        session_id: str = "",
    ) -> dict:
        started = time.monotonic()
        content = self._chat_content(
            system_prompt="你是模型接口连通性检查器。只回复 OK。",
            user_payload={"task": "connectivity_check"},
            max_tokens=16,
            scenario="connection_test",
            session_id=session_id,
        )
        return {
            "ok": True,
            "endpoint": self.endpoint,
            "model": self.config.model,
            "latency_ms": round((time.monotonic() - started) * 1000),
            "response_preview": content.strip()[:80],
        }

    def plan(
        self,
        *,
        instruction: str,
        path: str,
        profile: str,
        candidates: list[dict[str, Any]],
    ) -> list[ModelEdit]:
        candidate_payload = [
            {
                "target": item.get("target"),
                "line_no": item.get("line_no"),
                "field": item.get("field"),
                "current_value": item.get("value"),
                "description": item.get("description"),
                "record_id": item.get("record_id"),
                "keyword": item.get("keyword"),
            }
            for item in candidates[: self.config.max_candidates]
        ]
        system_prompt = (
            "你是 Prisma 自动化测试平台的输入卡修改规划器。"
            "你只能从用户提供的候选字段中选择目标，禁止发明 target。"
            "只输出 JSON 对象，格式为 "
            '{"edits":[{"target":"候选中的target","new_value":"新值",'
            '"reason":"简短理由"}]}。'
            "不要输出 Markdown，不要生成脚本，不要解释。"
            "如果无法确定，返回 {\"edits\":[]}。"
        )
        user_payload = {
            "instruction": instruction,
            "input_card": path,
            "profile": profile,
            "candidates": candidate_payload,
            "constraints": {
                "only_candidate_targets": True,
                "preserve_file_format": True,
                "max_edits": self.config.max_edits,
            },
        }
        plan = self._chat_json(
            system_prompt=system_prompt,
            user_payload=user_payload,
            scenario="input_plan",
        )
        raw_edits = plan.get("edits")
        if not isinstance(raw_edits, list):
            raise ProviderError("模型返回的 edits 必须是数组")
        edits: list[ModelEdit] = []
        for index, item in enumerate(raw_edits, 1):
            if not isinstance(item, dict):
                raise ProviderError(f"模型返回的第 {index} 个修改项格式无效")
            target = str(item.get("target") or "").strip()
            value = str(item.get("new_value") or "").strip()
            reason = str(item.get("reason") or "").strip()
            if not target or not value:
                raise ProviderError(
                    f"模型返回的第 {index} 个修改项缺少 target 或 new_value"
                )
            edits.append(ModelEdit(target=target, new_value=value, reason=reason))
        return edits

    def plan_script(
        self,
        *,
        instruction: str,
        project_id: str,
        software_options: list[dict[str, Any]],
        input_cards: list[str],
        candidates: list[dict[str, Any]],
        defaults: dict[str, Any],
    ) -> dict:
        candidate_payload = [
            {
                "card": item.get("card"),
                "target": item.get("target"),
                "current_value": item.get("value"),
                "line_no": item.get("line_no"),
                "field": item.get("field"),
                "description": item.get("description"),
                "record_id": item.get("record_id"),
                "keyword": item.get("keyword"),
            }
            for item in candidates[: self.config.max_candidates]
        ]
        system_prompt = (
            "你是 Prisma 自动化测试平台的测试剧本规划器。"
            "你只能生成结构化测试意图，禁止生成 Excel、Python、Shell 或执行命令。"
            "只输出 JSON 对象，字段为 software_key、input_card、script_path、"
            "prefix、count、start、run_dir_template、variables、checks。"
            "variables 每项格式为 "
            '{"target":"候选中的target","card":"候选中的card",'
            '"values":["用例1的新值","用例2的新值"],"reason":"简短理由"}。'
            "target 和 card 必须逐字来自候选列表，不得发明。"
            "checks 仅在用户明确给出结果关键字和期望值时生成，每项格式为 "
            '{"target":"结果关键字","values":["期望值..."],'
            '"evidence":"从用户原文连续摘录的、同时包含关键字和期望值的原句"}。'
            "不得推断或伪造期望值；没有明确期望值时 checks 必须为空。"
            "script_path 必须是项目内 .xlsx 相对路径，count 最多 60。"
            "count 必须等于 variables 和 checks 中每个 values 数组的长度，不得填 0。"
            "不要输出 Markdown，不要解释。"
        )
        user_payload = {
            "project_id": project_id,
            "instruction": instruction,
            "software_options": software_options,
            "input_cards": input_cards,
            "defaults": defaults,
            "candidates": candidate_payload,
            "constraints": {
                "only_candidate_targets": True,
                "max_cases": 60,
                "input_card_must_be_listed": True,
                "software_key_must_be_listed": True,
                "no_expected_value_invention": True,
                "no_code_generation": True,
            },
        }
        return self._chat_json(
            system_prompt=system_prompt,
            user_payload=user_payload,
            scenario="script_plan",
        )
