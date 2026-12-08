from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from ai.agent_runtime import AgentRuntime, AgentRuntimeError
from ai.config import AIConfig
from ai.provider import ProviderError
from ai.skills import seed_default_skills
from project_store import ProjectStore
from software import SoftwareLibrary


RAW_120 = "120   304010000   0.0     bipb    'prim'   0"
SKILL_ID = "nusolsys-lmr-workflow"


def tool_call(
    name: str,
    arguments: dict | None = None,
    *,
    call_id: str = "call-1",
    arguments_error: str = "",
) -> dict:
    values = arguments or {}
    return {
        "id": call_id,
        "name": name,
        "arguments": values,
        "arguments_json": json.dumps(values, ensure_ascii=False),
        "arguments_error": arguments_error,
    }


def answer(content: str) -> dict:
    return {"content": content, "tool_calls": []}


class ScriptedProvider:
    def __init__(self, responses: list[dict]):
        self.responses = list(responses)
        self.requests: list[dict] = []

    def chat(self, messages, tools=None, **kwargs):
        self.requests.append({
            "messages": messages,
            "tools": tools,
            "kwargs": kwargs,
        })
        if not self.responses:
            raise AssertionError("unexpected provider call")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class FailingProvider:
    def chat(self, messages, tools=None, **kwargs):
        raise ProviderError("upstream unavailable")


class AgentRuntimeTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="prisma-ai-agent-")
        self.addCleanup(self.temp_dir.cleanup)
        self.base = Path(self.temp_dir.name)
        self.skills_dir = self.base / "skills"
        seed_default_skills(self.skills_dir)
        self.skill_patch = patch("ai.skills.SKILLS_DIR", self.skills_dir)
        self.skill_patch.start()
        self.addCleanup(self.skill_patch.stop)
        self.library = SoftwareLibrary(self.base / "software-library")
        self.store = ProjectStore(
            self.base / "projects",
            software_library=self.library,
            workspace_root=self.base / "workspace",
        )
        self.project = self.store.create("agent-runtime", "nusolsyslmr")
        self.store.set_active(self.project.id)
        self.input_path = self.project.root / "inputs" / "indta.i"
        self.input_path.write_text(
            f"* NUSOLSYS input\n{RAW_120}\n",
            encoding="utf-8",
        )
        (self.project.root / "notes.txt").write_text(
            "agent reference text",
            encoding="utf-8",
        )
        self.config = AIConfig(provider="rule_based")

    def runtime(self, provider=None, *, max_rounds: int = 8) -> AgentRuntime:
        return AgentRuntime(
            self.project,
            self.library,
            config=self.config,
            provider=provider,
            max_rounds=max_rounds,
        )


class AgentRuntimeToolLoopTests(AgentRuntimeTestBase):
    def test_tool_call_runs_then_model_returns_final_answer(self) -> None:
        provider = ScriptedProvider([
            {
                "content": "",
                "tool_calls": [tool_call(
                    "search_input_fields",
                    {"query": "120"},
                )],
            },
            answer("已找到变量 120 的完整记录。"),
        ])
        agent = self.runtime(provider)

        session = agent.start(
            message="请检查变量 120",
            skill_id=SKILL_ID,
        )

        self.assertEqual(session["status"], "ready")
        self.assertEqual(session["final_answer"], "已找到变量 120 的完整记录。")
        self.assertEqual(len(session["tool_calls"]), 1)
        observation = json.loads(session["tool_calls"][0]["result_preview"])
        self.assertIn(RAW_120, observation["results"][0]["raw"])
        self.assertIn(RAW_120, session["tool_calls"][0]["result_preview"])

        second_messages = provider.requests[1]["messages"]
        tools = provider.requests[1]["tools"]
        self.assertTrue(any(item.get("role") == "tool" for item in second_messages))
        self.assertIn(
            "search_input_fields",
            [item["function"]["name"] for item in tools],
        )

    def test_model_request_carries_agent_session_and_turn_metadata(self) -> None:
        provider = ScriptedProvider([answer("元数据已记录。")])
        agent = self.runtime(provider)

        session = agent.start(
            message="检查 Agent 元数据",
            skill_id=SKILL_ID,
        )

        request = provider.requests[0]
        turn_id = session["messages"][0]["turn_id"]
        self.assertEqual(request["kwargs"]["scenario"], "agent_turn")
        self.assertEqual(
            request["kwargs"]["session_id"],
            session["session_id"],
        )
        self.assertEqual(request["kwargs"]["turn_id"], turn_id)

    def test_unknown_tool_is_rejected_before_execution(self) -> None:
        provider = ScriptedProvider([
            {
                "content": "",
                "tool_calls": [tool_call("apply_workflow", {"session_id": "wf-1"})],
            },
            answer("执行被安全策略拒绝。"),
        ])
        agent = self.runtime(provider)

        session = agent.start(
            message="直接应用计划",
            skill_id=SKILL_ID,
        )

        result = json.loads(session["tool_calls"][0]["result_preview"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "tool_not_allowed")
        self.assertEqual(session["status"], "ready")

    def test_missing_tool_argument_becomes_observation(self) -> None:
        provider = ScriptedProvider([
            {
                "content": "",
                "tool_calls": [tool_call("read_context", {})],
            },
            answer("缺少文件引用。"),
        ])
        agent = self.runtime(provider)

        session = agent.start(
            message="读取文件",
            skill_id=SKILL_ID,
        )

        result = json.loads(session["tool_calls"][0]["result_preview"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "invalid_tool_arguments")
        self.assertEqual(session["status"], "ready")

    def test_invalid_tool_arguments_json_becomes_observation(self) -> None:
        provider = ScriptedProvider([
            {
                "content": "",
                "tool_calls": [tool_call(
                    "search_input_fields",
                    {},
                    arguments_error="工具参数不是有效 JSON",
                )],
            },
            answer("工具参数无效。"),
        ])
        agent = self.runtime(provider)

        session = agent.start(
            message="检索变量",
            skill_id=SKILL_ID,
        )

        result = json.loads(session["tool_calls"][0]["result_preview"])
        self.assertEqual(result["code"], "invalid_tool_arguments")
        self.assertEqual(session["status"], "ready")

    def test_max_rounds_stops_runaway_tool_loop(self) -> None:
        provider = ScriptedProvider([
            {
                "content": "",
                "tool_calls": [tool_call("list_input_cards", {}, call_id=f"call-{index}")],
            }
            for index in range(3)
        ])
        agent = self.runtime(provider, max_rounds=2)

        with self.assertRaises(AgentRuntimeError) as raised:
            agent.start(
                message="持续调用工具",
                skill_id=SKILL_ID,
            )

        self.assertEqual(raised.exception.code, "agent_max_rounds")
        session = agent.status()
        self.assertEqual(session["status"], "failed")
        self.assertEqual(len(session["tool_calls"]), 2)
        self.assertIn(
            "max_rounds",
            [event["type"] for event in session["events"]],
        )

    def test_provider_failure_does_not_silently_fallback(self) -> None:
        agent = self.runtime(FailingProvider())

        with self.assertRaises(ProviderError):
            agent.start(
                message="查询变量 120",
                skill_id=SKILL_ID,
            )

        session = agent.status()
        self.assertEqual(session["status"], "failed")
        self.assertEqual(session["error"], "模型调用失败")
        self.assertIn(
            "provider_error",
            [event["type"] for event in session["events"]],
        )
        self.assertEqual(session["tool_calls"], [])


class AgentRuntimeContextSkillTests(AgentRuntimeTestBase):
    def test_file_reference_is_resolved_and_persisted(self) -> None:
        provider = ScriptedProvider([answer("已读取引用。")])
        agent = self.runtime(provider)

        session = agent.start(
            message="请分析 @notes.txt",
            skill_id=SKILL_ID,
        )

        self.assertEqual(session["references"][0]["path"], "notes.txt")
        model_user = provider.requests[0]["messages"][-1]["content"]
        self.assertIn("agent reference text", model_user)
        self.assertEqual(
            session["messages"][0]["references"][0]["path"],
            "notes.txt",
        )
        reference = session["messages"][0]["references"][0]
        self.assertEqual(reference["category"], "docs")
        self.assertEqual(len(reference["sha256"]), 64)
        self.assertEqual(reference["preview_chars"], len("agent reference text"))

        snapshot = session["messages"][0]["context_snapshot"]
        self.assertTrue(snapshot["snapshot_id"].startswith("ctx-"))
        self.assertEqual(snapshot["reference_count"], 1)
        self.assertGreater(snapshot["context_chars"], 0)
        snapshot_path = (
            self.project.root
            / ".prisma"
            / "ai"
            / "agents"
            / session["session_id"]
            / "contexts"
            / f"{snapshot['snapshot_id']}.json"
        )
        self.assertTrue(snapshot_path.is_file())
        stored = json.loads(snapshot_path.read_text(encoding="utf-8"))
        self.assertIn("agent reference text", stored["context_text"])

        audit = agent.context_snapshot(
            session["session_id"],
            snapshot["snapshot_id"],
        )
        self.assertEqual(audit["snapshot"]["turn_id"], snapshot["turn_id"])
        self.assertEqual(
            audit["snapshot"]["references"][0]["sha256"],
            reference["sha256"],
        )
        self.assertNotIn("context_text", audit["snapshot"])

    def test_explicit_references_are_allowlisted_to_project(self) -> None:
        provider = ScriptedProvider([answer("已读取显式引用。")])
        agent = self.runtime(provider)

        session = agent.start(
            message="读取上下文",
            skill_id=SKILL_ID,
            references=["notes.txt"],
        )

        self.assertEqual(session["references"][0]["path"], "notes.txt")

    def test_unknown_skill_is_rejected_by_server_registry(self) -> None:
        agent = self.runtime(ScriptedProvider([answer("unused")]))

        with self.assertRaises(Exception) as raised:
            agent.start(
                message="调用 Skill",
                skill_id="unknown-local-skill",
            )

        self.assertEqual(getattr(raised.exception, "code", ""), "skill_not_found")

    def test_capabilities_expose_read_only_tools_only(self) -> None:
        agent = self.runtime(ScriptedProvider([answer("unused")]))
        capabilities = agent.capabilities()
        tools = set(capabilities["agent"]["tools"])

        self.assertIn("search_context", tools)
        self.assertIn("plan_workflow", tools)
        self.assertNotIn("apply_workflow", tools)
        self.assertNotIn("run_workflow", tools)
        self.assertNotIn("rollback_workflow", tools)
        self.assertTrue(capabilities["agent"]["model_cannot_apply_run_or_rollback"])
        self.assertTrue(capabilities["agent"]["supports_context_categories"])
        self.assertTrue(capabilities["agent"]["supports_context_snapshots"])
        self.assertTrue(capabilities["agent"]["supports_session_retry"])
        self.assertTrue(capabilities["agent"]["supports_session_regenerate"])
        self.assertTrue(capabilities["agent"]["supports_session_rename"])
        self.assertTrue(capabilities["agent"]["supports_model_usage"])
        self.assertIn(
            "inputs",
            [item["id"] for item in capabilities["context"]["categories"]],
        )

    def test_plan_workflow_returns_pending_approval_plan(self) -> None:
        provider = ScriptedProvider([
            {
                "content": "",
                "tool_calls": [tool_call(
                    "plan_workflow",
                    {
                        "skill_id": SKILL_ID,
                        "instruction": "生成一个模拟用例",
                        "run_mode": "simulate",
                        "max_workers": 1,
                        "intent": {
                            "input_card": "indta.i",
                            "count": 1,
                            "prefix": "AG",
                            "run_dir_template": "test_cases/{case}",
                        },
                    },
                )],
            },
            answer("计划已生成，等待人工审批。"),
        ])
        agent = self.runtime(provider)

        session = agent.start(
            message="生成全流程测试计划",
            skill_id=SKILL_ID,
        )

        self.assertIsNotNone(session["workflow"])
        self.assertEqual(session["workflow"]["status"], "pending_approval")
        self.assertEqual(
            session["workflow_session_id"],
            session["workflow"]["session_id"],
        )
        self.assertIn(
            "workflow_planned",
            [event["type"] for event in session["events"]],
        )


class AgentRuntimePersistenceAndFallbackTests(AgentRuntimeTestBase):
    def test_session_can_be_reloaded_by_a_new_runtime_instance(self) -> None:
        first = self.runtime(ScriptedProvider([answer("persisted answer")]))
        session = first.start(
            message="persist this turn",
            skill_id=SKILL_ID,
        )

        second = self.runtime(ScriptedProvider([answer("unused")]))
        restored = second.status(session["session_id"])

        self.assertEqual(restored["final_answer"], "persisted answer")
        self.assertEqual(len(restored["messages"]), 2)
        session_path = (
            self.project.root
            / ".prisma"
            / "ai"
            / "agents"
            / session["session_id"]
            / "session.json"
        )
        self.assertTrue(session_path.is_file())

    def test_rule_fallback_returns_complete_raw_line_for_120(self) -> None:
        agent = self.runtime(provider=None)

        session = agent.start(
            message="变量 120",
            skill_id=SKILL_ID,
        )

        self.assertEqual(session["status"], "ready")
        self.assertIn(RAW_120, session["final_answer"])
        self.assertEqual(
            session["tool_calls"][0]["name"],
            "search_input_fields",
        )
        self.assertIn(RAW_120, session["tool_calls"][0]["result_preview"])

    def test_rule_fallback_does_not_plan_a_general_question(self) -> None:
        agent = self.runtime(provider=None)

        session = agent.start(
            message="全流程包括哪些步骤？",
            skill_id=SKILL_ID,
            intent={},
        )

        self.assertEqual(session["status"], "ready")
        self.assertIsNone(session["workflow"])
        self.assertNotIn(
            "plan_workflow",
            [item["name"] for item in session["tool_calls"]],
        )

    def test_turn_ids_are_unique_and_tool_calls_belong_to_their_turn(self) -> None:
        agent = self.runtime(provider=None)
        session = agent.start(
            message="变量 120",
            skill_id=SKILL_ID,
        )
        session = agent.send(
            session["session_id"],
            message="变量 120",
        )

        user_turns = [
            item for item in session["messages"] if item["role"] == "user"
        ]
        assistant_turns = [
            item for item in session["messages"] if item["role"] == "assistant"
        ]
        user_ids = [item["turn_id"] for item in user_turns]
        assistant_ids = [item["turn_id"] for item in assistant_turns]

        self.assertEqual(len(user_ids), 2)
        self.assertTrue(all(user_ids))
        self.assertEqual(len(set(user_ids)), len(user_ids))
        self.assertEqual(assistant_ids, user_ids)
        self.assertEqual(len(session["tool_calls"]), 2)
        self.assertEqual(
            {item["turn_id"] for item in session["tool_calls"]},
            set(user_ids),
        )

    def test_public_session_hides_active_turn_id(self) -> None:
        agent = self.runtime(provider=None)
        session = agent.start(
            message="变量 120",
            skill_id=SKILL_ID,
        )

        self.assertNotIn("active_turn_id", session)
        self.assertNotIn("active_turn_id", agent.status(session["session_id"]))
        self.assertNotIn("active_turn_id", agent.audit(session["session_id"]))

    def test_workflow_status_tool_refreshes_plan_and_audit(self) -> None:
        provider = ScriptedProvider([
            {
                "content": "",
                "tool_calls": [tool_call(
                    "plan_workflow",
                    {
                        "skill_id": SKILL_ID,
                        "instruction": "生成一个模拟用例",
                        "run_mode": "simulate",
                        "max_workers": 1,
                        "intent": {
                            "input_card": "indta.i",
                            "count": 1,
                            "prefix": "AG",
                            "run_dir_template": "test_cases/{case}",
                        },
                    },
                    call_id="plan-1",
                )],
            },
            answer("计划已生成，等待人工审批。"),
            {
                "content": "",
                "tool_calls": [tool_call(
                    "get_workflow_status",
                    {},
                    call_id="status-1",
                )],
            },
            answer("工作流已应用。"),
        ])
        agent = self.runtime(provider)
        session = agent.start(
            message="生成全流程测试计划",
            skill_id=SKILL_ID,
        )
        workflow_id = session["workflow_session_id"]

        agent.workflow.apply(
            workflow_id,
            approvals={
                "script": True,
                "result_table": True,
                "config_snapshot": True,
            },
        )
        session = agent.send(
            session["session_id"],
            message="读取当前工作流状态",
        )

        self.assertEqual(session["workflow"]["status"], "applied")
        status_call = next(
            item for item in session["tool_calls"]
            if item["name"] == "get_workflow_status"
        )
        self.assertEqual(
            status_call["turn_id"],
            [
                item["turn_id"] for item in session["messages"]
                if item["role"] == "user"
            ][-1],
        )
        self.assertIn(
            "workflow_status_refreshed",
            [event["type"] for event in session["events"]],
        )


class AgentRuntimeRetryAndRenameTests(AgentRuntimeTestBase):
    def test_retry_replays_last_failed_turn_without_duplicate_user_message(
        self,
    ) -> None:
        provider = ScriptedProvider([
            {
                "content": "",
                "tool_calls": [tool_call(
                    "search_input_fields",
                    {"query": "120"},
                )],
            },
            ProviderError(
                "upstream unavailable",
                code="provider_http_502",
                status_code=502,
            ),
            answer("重试后已生成回答。"),
        ])
        agent = self.runtime(provider)

        with self.assertRaises(ProviderError):
            agent.start(
                message="查询变量 120",
                skill_id=SKILL_ID,
            )
        failed = agent.status()
        session_id = failed["session_id"]
        self.assertEqual(failed["status"], "failed")
        self.assertTrue(failed["retryable"])
        self.assertEqual(failed["error_code"], "provider_http_502")
        user_turn_id = failed["messages"][0]["turn_id"]
        self.assertEqual(failed["messages"][0]["attempt_count"], 1)
        self.assertEqual(failed["tool_calls"][0]["attempt_count"], 1)

        retried = agent.retry(session_id)

        self.assertEqual(retried["status"], "ready")
        self.assertEqual(retried["final_answer"], "重试后已生成回答。")
        self.assertFalse(retried["retryable"])
        users = [item for item in retried["messages"] if item["role"] == "user"]
        assistants = [
            item for item in retried["messages"] if item["role"] == "assistant"
        ]
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0]["turn_id"], user_turn_id)
        self.assertEqual(users[0]["attempt_count"], 2)
        self.assertEqual(len(assistants), 1)
        self.assertEqual(assistants[0]["attempt_id"], users[0]["attempt_id"])
        self.assertEqual(assistants[0]["attempt_count"], 2)
        self.assertIn(
            "retry_requested",
            [event["type"] for event in retried["events"]],
        )

        retry_request = provider.requests[2]["messages"]
        self.assertFalse(
            any(item.get("role") == "tool" for item in retry_request)
        )
        session_path = (
            agent.session_root / session_id / "session.json"
        )
        stored = json.loads(session_path.read_text(encoding="utf-8"))
        self.assertEqual(
            [item["role"] for item in stored["model_messages"]],
            ["user", "assistant"],
        )

    def test_retry_rejects_ready_running_and_missing_context_sessions(
        self,
    ) -> None:
        agent = self.runtime(ScriptedProvider([answer("正常完成")]))
        completed = agent.start(
            message="已完成回合",
            skill_id=SKILL_ID,
        )
        with self.assertRaises(AgentRuntimeError) as ready:
            agent.retry(completed["session_id"])
        self.assertEqual(ready.exception.code, "agent_retry_not_allowed")

        self._set_session_status(agent, completed["session_id"], "running")
        with self.assertRaises(AgentRuntimeError) as running:
            agent.retry(completed["session_id"])
        self.assertEqual(running.exception.code, "agent_busy")

        failing = self.runtime(FailingProvider())
        with self.assertRaises(ProviderError):
            failing.start(
                message="缺少快照的重试",
                skill_id=SKILL_ID,
            )
        failed = failing.status()
        path = failing.session_root / failed["session_id"] / "session.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["messages"][0].pop("context_snapshot", None)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        with self.assertRaises(AgentRuntimeError) as missing:
            failing.retry(failed["session_id"])
        self.assertEqual(
            missing.exception.code,
            "agent_retry_context_missing",
        )

    def test_regenerate_replaces_last_answer_without_duplicate_turn(
        self,
    ) -> None:
        provider = ScriptedProvider([
            answer("第一次回答"),
            answer("再次回答后的内容"),
        ])
        agent = self.runtime(provider)
        session = agent.start(
            message="解释变量 120",
            skill_id=SKILL_ID,
        )
        turn_id = session["messages"][0]["turn_id"]
        previous_attempt_id = session["messages"][1]["attempt_id"]

        regenerated = agent.regenerate_last(session["session_id"])

        self.assertEqual(regenerated["status"], "ready")
        self.assertEqual(regenerated["final_answer"], "再次回答后的内容")
        users = [
            item for item in regenerated["messages"]
            if item["role"] == "user"
        ]
        assistants = [
            item for item in regenerated["messages"]
            if item["role"] == "assistant"
        ]
        self.assertEqual(len(users), 1)
        self.assertEqual(len(assistants), 1)
        self.assertEqual(users[0]["turn_id"], turn_id)
        self.assertEqual(assistants[0]["turn_id"], turn_id)
        self.assertNotEqual(assistants[0]["attempt_id"], previous_attempt_id)
        self.assertEqual(assistants[0]["attempt_id"], users[0]["attempt_id"])
        self.assertEqual(assistants[0]["attempt_count"], 2)
        regenerate_event = next(
            item for item in regenerated["events"]
            if item["type"] == "regenerate_requested"
        )
        self.assertEqual(
            regenerate_event["previous_attempt_id"],
            previous_attempt_id,
        )
        session_path = (
            agent.session_root / session["session_id"] / "session.json"
        )
        stored = json.loads(session_path.read_text(encoding="utf-8"))
        self.assertEqual(
            [item["role"] for item in stored["model_messages"]],
            ["user", "assistant"],
        )

    def test_regenerate_rejects_failed_and_running_sessions(self) -> None:
        agent = self.runtime(ScriptedProvider([answer("正常完成")]))
        completed = agent.start(
            message="正常回合",
            skill_id=SKILL_ID,
        )
        self._set_session_status(agent, completed["session_id"], "running")
        with self.assertRaises(AgentRuntimeError) as running:
            agent.regenerate_last(completed["session_id"])
        self.assertEqual(running.exception.code, "agent_busy")

        self._set_session_status(agent, completed["session_id"], "failed")
        with self.assertRaises(AgentRuntimeError) as failed:
            agent.regenerate_last(completed["session_id"])
        self.assertEqual(
            failed.exception.code,
            "agent_regenerate_not_allowed",
        )

    def test_rename_session_persists_and_is_searchable(self) -> None:
        agent = self.runtime(ScriptedProvider([answer("标题测试回答")]))
        session = agent.start(
            message="原始标题",
            skill_id=SKILL_ID,
        )

        renamed = agent.rename_session(
            session["session_id"],
            "  回归排查   2026-12-02  ",
        )
        self.assertEqual(renamed["title"], "回归排查 2026-12-02")
        listed = agent.list_sessions(query="回归排查")["sessions"]
        self.assertEqual(
            [item["session_id"] for item in listed],
            [session["session_id"]],
        )
        self.assertEqual(listed[0]["title"], "回归排查 2026-12-02")

        with self.assertRaises(AgentRuntimeError) as empty:
            agent.rename_session(session["session_id"], "   ")
        self.assertEqual(empty.exception.code, "invalid_agent_title")
        with self.assertRaises(AgentRuntimeError) as too_long:
            agent.rename_session(session["session_id"], "x" * 81)
        self.assertEqual(too_long.exception.code, "invalid_agent_title")

        self._set_session_status(agent, session["session_id"], "running")
        with self.assertRaises(AgentRuntimeError) as running:
            agent.rename_session(session["session_id"], "运行中标题")
        self.assertEqual(running.exception.code, "agent_busy")

    def _set_session_status(
        self,
        agent: AgentRuntime,
        session_id: str,
        status: str,
    ) -> None:
        path = agent.session_root / session_id / "session.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["status"] = status
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


class AgentRuntimeKnowledgeAndHistoryTests(AgentRuntimeTestBase):
    def test_knowledge_tool_returns_bounded_provenance_and_excerpt(self) -> None:
        provider = ScriptedProvider([
            {
                "content": "",
                "tool_calls": [tool_call(
                    "search_project_knowledge",
                    {
                        "query": "agent reference",
                        "category": "docs",
                        "limit": 3,
                    },
                )],
            },
            answer("已从 notes.txt 找到证据。"),
        ])
        agent = self.runtime(provider)

        session = agent.start(
            message="检索项目知识",
            skill_id=SKILL_ID,
        )

        result = json.loads(session["tool_calls"][0]["result_preview"])
        self.assertTrue(result["ok"])
        evidence = next(
            item for item in result["results"]
            if item["path"] == "notes.txt"
        )
        self.assertEqual(evidence["start_line"], 1)
        self.assertEqual(evidence["end_line"], 1)
        self.assertEqual(evidence["category"], "docs")
        self.assertEqual(len(evidence["sha256"]), 64)
        self.assertIn("agent reference text", evidence["excerpt"])
        self.assertLessEqual(len(evidence["excerpt"]), 900)

    def test_sessions_can_be_searched_and_are_sorted_by_update_time(self) -> None:
        provider = ScriptedProvider([
            answer("第一条回答"),
            answer("第二条回答"),
        ])
        agent = self.runtime(provider)
        first = agent.start(
            message="第一条检索记录",
            skill_id=SKILL_ID,
        )
        second = agent.start(
            message="第二条独立标记",
            skill_id=SKILL_ID,
        )
        self._set_session_updated_at(
            agent,
            first["session_id"],
            "2024-01-01T00:00:00+00:00",
        )
        self._set_session_updated_at(
            agent,
            second["session_id"],
            "2025-01-01T00:00:00+00:00",
        )

        all_sessions = agent.list_sessions(limit=20)["sessions"]
        self.assertEqual(
            [item["session_id"] for item in all_sessions[:2]],
            [second["session_id"], first["session_id"]],
        )

        matched = agent.list_sessions(query="独立标记")["sessions"]
        self.assertEqual(
            [item["session_id"] for item in matched],
            [second["session_id"]],
        )
        self.assertEqual(matched[0]["turn_count"], 1)
        self.assertIn("第二条回答", matched[0]["answer_excerpt"])

    def test_delete_session_removes_history_and_reports_missing(self) -> None:
        agent = self.runtime(ScriptedProvider([answer("可删除会话")]))
        session = agent.start(
            message="准备删除",
            skill_id=SKILL_ID,
        )
        session_dir = agent.session_root / session["session_id"]
        self.assertTrue(session_dir.is_dir())

        deleted = agent.delete_session(session["session_id"])
        self.assertTrue(deleted["deleted"])
        self.assertFalse(session_dir.exists())

        with self.assertRaises(AgentRuntimeError) as missing:
            agent.delete_session(session["session_id"])
        self.assertEqual(missing.exception.code, "agent_session_not_found")
        self.assertEqual(missing.exception.status_code, 404)

    def test_delete_session_rejects_traversal_and_running_session(self) -> None:
        agent = self.runtime(ScriptedProvider([answer("运行中会话")]))
        session = agent.start(
            message="运行中不可删除",
            skill_id=SKILL_ID,
        )

        with self.assertRaises(AgentRuntimeError) as traversal:
            agent.delete_session("../outside")
        self.assertEqual(traversal.exception.code, "invalid_agent_session")
        self.assertEqual(traversal.exception.status_code, 400)

        self._set_session_status(agent, session["session_id"], "running")
        with self.assertRaises(AgentRuntimeError) as running:
            agent.delete_session(session["session_id"])
        self.assertEqual(running.exception.code, "agent_busy")
        self.assertEqual(running.exception.status_code, 409)

    def _set_session_updated_at(
        self,
        agent: AgentRuntime,
        session_id: str,
        updated_at: str,
    ) -> None:
        path = agent.session_root / session_id / "session.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["updated_at"] = updated_at
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def _set_session_status(
        self,
        agent: AgentRuntime,
        session_id: str,
        status: str,
    ) -> None:
        path = agent.session_root / session_id / "session.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["status"] = status
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


class AgentApiTests(AgentRuntimeTestBase):
    def setUp(self) -> None:
        super().setUp()
        from api import server

        self.server_module = server
        self.agent = self.runtime(provider=None)
        self.patches = [
            patch.object(server, "SOFTWARE_LIBRARY", self.library),
            patch.object(server, "STORE", self.store),
            patch.object(server, "AgentRuntime", return_value=self.agent),
        ]
        for active in self.patches:
            active.start()
            self.addCleanup(active.stop)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def request(self, method: str, path: str, payload: dict | None = None):
        connection = http.client.HTTPConnection(
            "127.0.0.1",
            self.httpd.server_port,
            timeout=10,
        )
        try:
            body = (
                json.dumps(payload, ensure_ascii=False).encode("utf-8")
                if payload is not None
                else None
            )
            headers = {"Content-Type": "application/json"} if body else {}
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            data = json.loads(response.read().decode("utf-8") or "{}")
            return response.status, data
        finally:
            connection.close()

    def test_all_agent_routes_share_the_same_persisted_session(self) -> None:
        status, capabilities = self.request(
            "GET",
            "/api/ai/agent/capabilities",
        )
        self.assertEqual(status, 200, capabilities)
        self.assertTrue(capabilities["agent"]["supports_references"])
        self.assertTrue(capabilities["context"]["snapshot_supported"])

        status, started = self.request(
            "POST",
            "/api/ai/agent/start",
            {
                "message": "变量 120",
                "skill_id": SKILL_ID,
                "references": ["notes.txt"],
            },
        )
        self.assertEqual(status, 200, started)
        session_id = started["session_id"]
        self.assertIn(RAW_120, started["final_answer"])
        snapshot = started["messages"][0]["context_snapshot"]
        self.assertEqual(started["messages"][0]["references"][0]["path"], "notes.txt")

        status, watched = self.request(
            "GET",
            "/api/ai/agent/context?session_id=" +
            session_id +
            "&snapshot_id=" +
            snapshot["snapshot_id"],
        )
        self.assertEqual(status, 200, watched)
        self.assertEqual(
            watched["snapshot"]["references"][0]["category"],
            "docs",
        )
        self.assertNotIn("context_text", watched["snapshot"])

        status, messaged = self.request(
            "POST",
            "/api/ai/agent/message",
            {
                "session_id": session_id,
                "message": "变量 120",
            },
        )
        self.assertEqual(status, 200, messaged)
        self.assertEqual(messaged["session_id"], session_id)

        status, ran = self.request(
            "POST",
            "/api/ai/agent/run",
            {
                "session_id": session_id,
                "message": "生成全流程测试计划",
            },
        )
        self.assertEqual(status, 200, ran)
        self.assertEqual(ran["workflow"]["status"], "pending_approval")

        workflow_id = ran["workflow"]["session_id"]
        status, applied = self.request(
            "POST",
            "/api/ai/workflow/apply",
            {
                "session_id": workflow_id,
                "approvals": {
                    "script": True,
                    "result_table": True,
                    "config_snapshot": True,
                },
            },
        )
        self.assertEqual(status, 200, applied)

        status, synced = self.request(
            "POST",
            "/api/ai/agent/workflow/sync",
            {"session_id": session_id},
        )
        self.assertEqual(status, 200, synced)
        self.assertEqual(synced["workflow"]["status"], "applied")

        status, current = self.request(
            "GET",
            f"/api/ai/agent/status?session_id={session_id}",
        )
        self.assertEqual(status, 200, current)
        self.assertEqual(current["workflow"]["status"], "applied")

        status, audit = self.request(
            "GET",
            f"/api/ai/agent/audit/{session_id}",
        )
        self.assertEqual(status, 200, audit)
        self.assertIn("workflow_planned", [item["type"] for item in audit["events"]])
        self.assertIn(
            "workflow_status_synced",
            [item["type"] for item in audit["events"]],
        )

        status, cancelled = self.request(
            "POST",
            "/api/ai/agent/cancel",
            {"session_id": session_id},
        )
        self.assertEqual(status, 200, cancelled)
        self.assertTrue(cancelled["cancellation_requested"])

    def test_session_history_and_delete_routes(self) -> None:
        status, started = self.request(
            "POST",
            "/api/ai/agent/start",
            {
                "message": "历史检索专用标记",
                "skill_id": SKILL_ID,
            },
        )
        self.assertEqual(status, 200, started)
        session_id = started["session_id"]

        status, listed = self.request(
            "GET",
            "/api/ai/agent/sessions?q=%E5%8E%86%E5%8F%B2%E6%A3%80%E7%B4%A2&limit=10",
        )
        self.assertEqual(status, 200, listed)
        self.assertEqual(
            [item["session_id"] for item in listed["sessions"]],
            [session_id],
        )

        status, deleted = self.request(
            "POST",
            "/api/ai/agent/delete",
            {"session_id": session_id},
        )
        self.assertEqual(status, 200, deleted)
        self.assertTrue(deleted["deleted"])

        status, missing = self.request(
            "GET",
            f"/api/ai/agent/status?session_id={session_id}",
        )
        self.assertEqual(status, 404, missing)
        self.assertEqual(missing["code"], "agent_session_not_found")

        status, rejected = self.request(
            "POST",
            "/api/ai/agent/delete",
            {"session_id": "../outside"},
        )
        self.assertEqual(status, 400, rejected)
        self.assertEqual(rejected["code"], "invalid_agent_session")

    def test_retry_and_rename_routes(self) -> None:
        status, started = self.request(
            "POST",
            "/api/ai/agent/start",
            {
                "message": "需要重试的回合",
                "skill_id": SKILL_ID,
            },
        )
        self.assertEqual(status, 200, started)
        session_id = started["session_id"]

        status, renamed = self.request(
            "POST",
            "/api/ai/agent/rename",
            {
                "session_id": session_id,
                "title": "接口重命名会话",
            },
        )
        self.assertEqual(status, 200, renamed)
        self.assertEqual(renamed["title"], "接口重命名会话")

        status, listed = self.request(
            "GET",
            "/api/ai/agent/sessions?q=%E6%8E%A5%E5%8F%A3%E9%87%8D%E5%91%BD%E5%90%8D",
        )
        self.assertEqual(status, 200, listed)
        self.assertEqual(listed["sessions"][0]["title"], "接口重命名会话")

        status, rejected = self.request(
            "POST",
            "/api/ai/agent/retry",
            {"session_id": session_id},
        )
        self.assertEqual(status, 409, rejected)
        self.assertEqual(rejected["code"], "agent_retry_not_allowed")

        path = (
            self.agent.session_root / session_id / "session.json"
        )
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["status"] = "failed"
        payload["retryable"] = True
        payload["error"] = "模拟失败"
        payload["error_code"] = "provider_http_502"
        payload["final_answer"] = ""
        payload["messages"] = [
            item for item in payload["messages"]
            if item.get("role") != "assistant"
        ]
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        status, retried = self.request(
            "POST",
            "/api/ai/agent/retry",
            {"session_id": session_id},
        )
        self.assertEqual(status, 200, retried)
        self.assertEqual(retried["status"], "ready")
        self.assertEqual(
            len([
                item for item in retried["messages"]
                if item.get("role") == "user"
            ]),
            1,
        )
        self.assertEqual(retried["messages"][0]["attempt_count"], 2)

    def test_regenerate_route(self) -> None:
        status, started = self.request(
            "POST",
            "/api/ai/agent/start",
            {
                "message": "需要再次回答的回合",
                "skill_id": SKILL_ID,
            },
        )
        self.assertEqual(status, 200, started)

        status, regenerated = self.request(
            "POST",
            "/api/ai/agent/regenerate",
            {"session_id": started["session_id"]},
        )
        self.assertEqual(status, 200, regenerated)
        self.assertEqual(regenerated["session_id"], started["session_id"])
        self.assertEqual(
            len([
                item for item in regenerated["messages"]
                if item.get("role") == "assistant"
            ]),
            1,
        )
        self.assertEqual(regenerated["messages"][1]["attempt_count"], 2)


if __name__ == "__main__":
    unittest.main()
