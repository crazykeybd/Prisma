"""Model gateway and deterministic instruction parsing."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from ai.config import AIConfig


class ProviderError(RuntimeError):
    pass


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
    text = str(content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ProviderError("模型未返回 JSON 修改计划")
    try:
        payload = json.loads(text[start:end + 1])
    except json.JSONDecodeError as exc:
        raise ProviderError(f"模型返回的 JSON 无法解析: {exc}") from exc
    if not isinstance(payload, dict):
        raise ProviderError("模型返回的修改计划必须是 JSON 对象")
    return payload


class OpenAICompatibleProvider:
    def __init__(self, config: AIConfig):
        self.config = config

    @property
    def endpoint(self) -> str:
        base = self.config.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return base + "/chat/completions"

    def _chat_content(
        self,
        *,
        system_prompt: str,
        user_payload: dict[str, Any],
        max_tokens: int | None = None,
    ) -> str:
        payload = {
            "model": self.config.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": json.dumps(
                        user_payload, ensure_ascii=False, separators=(",", ":")
                    ),
                },
            ],
        }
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
            raise ProviderError(
                f"模型接口返回 HTTP {exc.code}: {detail or exc.reason}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ProviderError(f"无法连接模型接口: {exc}") from exc

        try:
            payload = json.loads(raw)
            content = payload["choices"][0]["message"]["content"]
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
            raise ProviderError("模型接口响应格式不符合 OpenAI Chat 兼容格式") from exc
        if not isinstance(content, str):
            raise ProviderError("模型返回内容不是文本")
        return content

    def _chat_json(
        self,
        *,
        system_prompt: str,
        user_payload: dict[str, Any],
    ) -> dict:
        content = self._chat_content(
            system_prompt=system_prompt,
            user_payload=user_payload,
        )
        return _extract_json_object(content)

    def test_connection(self) -> dict:
        started = time.monotonic()
        content = self._chat_content(
            system_prompt="你是模型接口连通性检查器。只回复 OK。",
            user_payload={"task": "connectivity_check"},
            max_tokens=16,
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
        )
