from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

from ai.config import AIConfig
from ai.script_agent import ScriptAgentError, ScriptGenerationAgent
from api.script_wizard import MAX_CASES
from project_store import Project, ProjectStore
from software import SoftwareLibrary


def positional_line(values: str, description: str) -> str:
    return values.ljust(19) + description


def sample_text() -> str:
    return (
        positional_line("2", "SG数目-蒸发器和过热器总数")
        + "\r\n"
        + positional_line(
            "1 2 3 4",
            "系统中的编号-过热器钠侧，过热器水侧，蒸发器钠侧，蒸发器水侧",
        )
        + "\r\n"
        + positional_line("8", "壁面材料 !过热器 #1 2")
        + "\r\n"
    )


class ScriptGenerationAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="prisma-ai-script-")
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name) / "workspace"
        (self.root / "inputs").mkdir(parents=True)
        self.deck = self.root / "inputs" / "CheckSGInput.txt"
        self.deck.write_bytes(sample_text().encode("gb18030"))
        self.project = Project(
            id="test-project",
            name="AI 剧本测试",
            root=self.root,
            software_key="relap5",
            software_name="RELAP5",
            legacy=True,
        )
        self.config = AIConfig(
            provider="rule_based",
            max_file_bytes=1024 * 1024,
            max_candidates=80,
            max_edits=10,
        )
        self.agent = ScriptGenerationAgent(self.project, self.config)

    def intent(self, **overrides) -> dict:
        data = {
            "software_key": "relap5",
            "input_card": "CheckSGInput.txt",
            "count": 3,
            "variables": [
                {"target": "L2:2@2", "values": ["1", "2", "3"]},
            ],
            "checks": [],
        }
        data.update(overrides)
        return data

    def model_agent(self) -> ScriptGenerationAgent:
        return ScriptGenerationAgent(
            self.project,
            AIConfig(
                provider="openai_compatible",
                base_url="http://model.invalid/v1",
                model="test-model",
                max_file_bytes=1024 * 1024,
                max_candidates=80,
                max_edits=10,
            ),
        )

    def test_rule_plan_creates_three_cases_with_seven_columns(self) -> None:
        plan = self.agent.plan(
            instruction=(
                "基于 CheckSGInput.txt 生成3个用例，"
                "变量 L2:2@2 的值依次为 1、2、3"
            ),
            script_path="data/ai_generated.xlsx",
        )

        self.assertEqual(plan["status"], "pending_approval")
        self.assertEqual(plan["provider"]["name"], "rule_based")
        summary = plan["plan"]["summary"]
        self.assertEqual(summary["case_count"], 3)
        self.assertEqual(summary["step_count"], 9)
        self.assertEqual(summary["variable_count"], 1)
        self.assertEqual(
            plan["plan"]["intent"]["variables"][0]["values"],
            ["1", "2", "3"],
        )
        cases = plan["plan"]["cases"]
        self.assertEqual([case["no"] for case in cases], ["AI-01", "AI-02", "AI-03"])
        self.assertTrue(all(len(row) == 7 for case in cases for row in case["rows"]))
        self.assertFalse((self.root / "data" / "ai_generated.xlsx").exists())

    def test_create_requires_explicit_approval(self) -> None:
        plan = self.agent.plan(
            intent=self.intent(),
            script_path="data/generated.xlsx",
        )
        with self.assertRaises(ScriptAgentError) as raised:
            self.agent.create(plan["session_id"], approved=False)
        self.assertEqual(raised.exception.code, "approval_required")
        self.assertFalse((self.root / "data" / "generated.xlsx").exists())

    def test_existing_output_requires_overwrite(self) -> None:
        target = self.root / "data" / "generated.xlsx"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"old")

        with self.assertRaises(ScriptAgentError) as raised:
            self.agent.plan(
                intent=self.intent(),
                script_path="data/generated.xlsx",
            )
        self.assertEqual(raised.exception.code, "output_exists")
        self.assertEqual(raised.exception.status_code, 409)

        plan = self.agent.plan(
            intent=self.intent(),
            script_path="data/generated.xlsx",
            overwrite=True,
        )
        self.assertTrue(plan["plan"]["intent"]["output_existed"])
        self.assertTrue(plan["plan"]["intent"]["overwrite"])
        self.assertEqual(plan["plan"]["summary"]["risk"], "high")

    def test_rejects_unsafe_script_paths(self) -> None:
        paths = [
            str(self.root / "data" / "absolute.xlsx"),
            "../outside.xlsx",
            "data/not_excel.txt",
        ]
        for path in paths:
            with self.subTest(path=path):
                with self.assertRaises(ScriptAgentError) as raised:
                    self.agent.plan(intent=self.intent(), script_path=path)
                self.assertEqual(raised.exception.code, "invalid_script_path")

    def test_rejects_input_card_outside_inputs(self) -> None:
        (self.root / "outside.txt").write_text("1 value\n", encoding="utf-8")
        for card in ("../outside.txt", str(self.root / "outside.txt")):
            with self.subTest(card=card):
                with self.assertRaises(ScriptAgentError) as raised:
                    self.agent.plan(
                        intent=self.intent(input_card=card),
                        script_path="data/generated.xlsx",
                    )
                self.assertEqual(raised.exception.code, "invalid_input_card")

    def test_rejects_unknown_variable_target(self) -> None:
        intent = self.intent(
            count=1,
            variables=[{"target": "L99:1@99", "values": ["1"]}],
        )
        with self.assertRaises(ScriptAgentError) as raised:
            self.agent.plan(
                intent=intent,
                script_path="data/generated.xlsx",
            )
        self.assertEqual(raised.exception.code, "target_not_found")

    def test_model_cannot_choose_target_outside_candidates(self) -> None:
        with patch(
            "ai.script_agent.OpenAICompatibleProvider.plan_script",
            return_value={
                "software_key": "relap5",
                "input_card": "CheckSGInput.txt",
                "count": 1,
                "variables": [
                    {
                        "card": "CheckSGInput.txt",
                        "target": "L99:1@99",
                        "values": ["1"],
                    }
                ],
                "checks": [],
            },
        ):
            with self.assertRaises(ScriptAgentError) as raised:
                self.model_agent().plan(
                    instruction="生成1个用例",
                    script_path="data/generated.xlsx",
                )
        self.assertEqual(raised.exception.code, "invalid_model_target")

    def test_model_zero_count_is_derived_from_explicit_values(self) -> None:
        values = ["0.1", "0.01", "0.001", "0.005"]
        response = {
            "software_key": "relap5",
            "input_card": "CheckSGInput.txt",
            "count": 0,
            "variables": [
                {
                    "card": "CheckSGInput.txt",
                    "target": "L2:2@2",
                    "values": values,
                }
            ],
            "checks": [],
        }
        with patch(
            "ai.script_agent.OpenAICompatibleProvider.plan_script",
            return_value=response,
        ):
            plan = self.model_agent().plan(
                instruction=(
                    "新增测试用例：L2:2@2的值依次改为"
                    "0.1，0.01，0.001，0.005"
                ),
                script_path="data/generated.xlsx",
            )

        self.assertEqual(plan["plan"]["summary"]["case_count"], 4)
        self.assertEqual(
            plan["plan"]["intent"]["variables"][0]["values"],
            values,
        )

    def test_rule_count_is_derived_from_explicit_values(self) -> None:
        plan = self.agent.plan(
            instruction=(
                "新增测试用例：L2:2@2的值依次改为"
                "0.1，0.01，0.001，0.005"
            ),
            script_path="data/generated.xlsx",
        )

        self.assertEqual(plan["plan"]["summary"]["case_count"], 4)
        self.assertEqual(
            plan["plan"]["intent"]["variables"][0]["values"],
            ["0.1", "0.01", "0.001", "0.005"],
        )

    def test_explicit_case_count_conflicting_with_values_is_rejected(self) -> None:
        with self.assertRaises(ScriptAgentError) as raised:
            self.agent.plan(
                instruction=(
                    "生成2个用例，把 L2:2@2 的值依次改为"
                    "0.1，0.01，0.001，0.005"
                ),
                script_path="data/generated.xlsx",
            )

        self.assertEqual(raised.exception.code, "invalid_values")
        self.assertEqual(raised.exception.details["expected"], 2)
        self.assertEqual(raised.exception.details["actual"], 4)

    def test_inconsistent_value_list_lengths_are_rejected(self) -> None:
        response = {
            "software_key": "relap5",
            "input_card": "CheckSGInput.txt",
            "variables": [
                {
                    "card": "CheckSGInput.txt",
                    "target": "L2:2@2",
                    "values": ["1", "2", "3", "4"],
                }
            ],
            "checks": [
                {
                    "target": "pressure",
                    "values": ["1", "2", "3"],
                    "evidence": "pressure 1 2 3",
                }
            ],
        }
        with patch(
            "ai.script_agent.OpenAICompatibleProvider.plan_script",
            return_value=response,
        ):
            with self.assertRaises(ScriptAgentError) as raised:
                self.model_agent().plan(
                    instruction="生成测试用例",
                    script_path="data/generated.xlsx",
                )

        self.assertEqual(raised.exception.code, "invalid_values")
        self.assertIn("variables[1]=4", str(raised.exception))

    def test_derived_case_count_above_limit_is_rejected(self) -> None:
        response = {
            "software_key": "relap5",
            "input_card": "CheckSGInput.txt",
            "count": 0,
            "variables": [
                {
                    "card": "CheckSGInput.txt",
                    "target": "L2:2@2",
                    "values": [str(index) for index in range(MAX_CASES + 1)],
                }
            ],
            "checks": [],
        }
        with patch(
            "ai.script_agent.OpenAICompatibleProvider.plan_script",
            return_value=response,
        ):
            with self.assertRaises(ScriptAgentError) as raised:
                self.model_agent().plan(
                    instruction="生成测试用例",
                    script_path="data/generated.xlsx",
                )

        self.assertEqual(raised.exception.code, "invalid_spec")
        self.assertIn(str(MAX_CASES + 1), str(raised.exception))

    def test_model_cannot_invent_expected_value_without_evidence(self) -> None:
        response = {
            "software_key": "relap5",
            "input_card": "CheckSGInput.txt",
            "count": 1,
            "variables": [
                {
                    "card": "CheckSGInput.txt",
                    "target": "L2:2@2",
                    "values": ["9"],
                }
            ],
            "checks": [
                {
                    "target": "pressure",
                    "values": ["15.5"],
                    "evidence": "",
                }
            ],
        }
        with patch(
            "ai.script_agent.OpenAICompatibleProvider.plan_script",
            return_value=response,
        ):
            with self.assertRaises(ScriptAgentError) as raised:
                self.model_agent().plan(
                    instruction="生成1个用例",
                    script_path="data/generated.xlsx",
                )
        self.assertEqual(raised.exception.code, "unverified_expectation")

    def test_rejects_case_count_above_limit(self) -> None:
        with self.assertRaises(ScriptAgentError) as raised:
            self.agent.plan(
                intent=self.intent(count=MAX_CASES + 1),
                script_path="data/generated.xlsx",
            )
        self.assertEqual(raised.exception.code, "invalid_spec")

    def test_stale_plan_is_rejected(self) -> None:
        target = self.root / "data" / "generated.xlsx"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"base")
        plan = self.agent.plan(
            intent=self.intent(),
            script_path="data/generated.xlsx",
            overwrite=True,
        )
        target.write_bytes(b"changed")

        with self.assertRaises(ScriptAgentError) as raised:
            self.agent.create(plan["session_id"], approved=True)
        self.assertEqual(raised.exception.code, "stale_plan")
        self.assertEqual(target.read_bytes(), b"changed")

    def test_create_verifies_workbook_content(self) -> None:
        target = self.root / "data" / "generated.xlsx"
        plan = self.agent.plan(
            intent=self.intent(),
            script_path="data/generated.xlsx",
        )
        created = self.agent.create(plan["session_id"], approved=True)

        self.assertEqual(created["status"], "created")
        self.assertEqual(created["case_count"], 3)
        self.assertTrue(target.is_file())
        workbook = load_workbook(target, read_only=True, data_only=True)
        try:
            self.assertEqual(workbook.sheetnames, ["testcase"])
            rows = list(workbook["testcase"].iter_rows(values_only=True))
        finally:
            workbook.close()
        self.assertEqual(
            list(rows[0]),
            [
                "编号",
                "运行目录",
                "action",
                "object",
                "参数1",
                "参数2",
                "参数3",
                "参数4",
            ],
        )
        self.assertEqual(rows[1][0], "AI-01")
        self.assertEqual(
            rows[2][2:6],
            ("modify_inp", "CheckSGInput.txt", "L2:2@2", "1"),
        )
        self.assertEqual(rows[4][0], "AI-02")
        self.assertEqual(rows[5][5], "2")
        self.assertEqual(rows[8][5], "3")

    def test_rollback_restores_previous_workbook(self) -> None:
        target = self.root / "data" / "generated.xlsx"
        target.parent.mkdir(parents=True)
        original = b"previous workbook bytes"
        target.write_bytes(original)
        plan = self.agent.plan(
            intent=self.intent(),
            script_path="data/generated.xlsx",
            overwrite=True,
        )
        self.agent.create(plan["session_id"], approved=True)
        self.assertNotEqual(target.read_bytes(), original)

        rolled_back = self.agent.rollback(plan["session_id"], approved=True)

        self.assertEqual(rolled_back["status"], "rolled_back")
        self.assertEqual(target.read_bytes(), original)

    def test_post_verify_failure_restores_previous_workbook(self) -> None:
        target = self.root / "data" / "generated.xlsx"
        target.parent.mkdir(parents=True)
        original = b"previous workbook bytes"
        target.write_bytes(original)
        plan = self.agent.plan(
            intent=self.intent(),
            script_path="data/generated.xlsx",
            overwrite=True,
        )
        with patch.object(
            self.agent,
            "_verify_workbook",
            side_effect=RuntimeError("simulated verification failure"),
        ):
            with self.assertRaises(ScriptAgentError) as raised:
                self.agent.create(plan["session_id"], approved=True)

        self.assertEqual(raised.exception.code, "post_verify_failed")
        self.assertEqual(target.read_bytes(), original)
        audit = self.agent.audit_payload(plan["session_id"])
        self.assertEqual(audit["status"], "pending_approval")
        self.assertIn(
            "auto_rolled_back",
            [event["type"] for event in audit["events"]],
        )

    def test_audit_tracks_plan_create_and_rollback(self) -> None:
        plan = self.agent.plan(
            intent=self.intent(),
            script_path="data/generated.xlsx",
        )
        self.agent.preview(plan["session_id"])
        self.agent.create(plan["session_id"], approved=True)
        self.agent.rollback(plan["session_id"], approved=True)

        audit = self.agent.audit_payload(plan["session_id"])
        self.assertEqual(audit["status"], "rolled_back")
        self.assertEqual(
            [event["type"] for event in audit["events"]],
            ["planned", "previewed", "created", "rolled_back"],
        )
        self.assertFalse((self.root / "data" / "generated.xlsx").exists())


class ScriptAIApiTests(unittest.TestCase):
    def setUp(self) -> None:
        from api import server

        self.server_module = server
        self.temp_dir = tempfile.TemporaryDirectory(prefix="prisma-ai-script-api-")
        self.addCleanup(self.temp_dir.cleanup)
        self.base = Path(self.temp_dir.name)
        self.workspace = self.base / "workspace"
        (self.workspace / "inputs").mkdir(parents=True)
        (self.workspace / "inputs" / "CheckSGInput.txt").write_bytes(
            sample_text().encode("gb18030")
        )
        self.library = SoftwareLibrary(self.base / "software-library")
        self.store = ProjectStore(
            self.base / "projects",
            software_library=self.library,
            workspace_root=self.workspace,
        )
        self.patches = [
            patch.object(server, "SOFTWARE_LIBRARY", self.library),
            patch.object(server, "STORE", self.store),
            patch(
                "ai.script_agent.load_ai_config",
                return_value=AIConfig(provider="rule_based"),
            ),
        ]
        for active in self.patches:
            active.start()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever,
            daemon=True,
        )
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        for active in self.patches:
            active.stop()

    def request(self, method: str, path: str, payload: dict | None = None):
        connection = http.client.HTTPConnection(
            "127.0.0.1",
            self.httpd.server_address[1],
            timeout=15,
        )
        try:
            body = json.dumps(payload).encode("utf-8") if payload is not None else None
            headers = {"Content-Type": "application/json"} if body else {}
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            data = json.loads(response.read().decode("utf-8") or "{}")
            return response.status, data
        finally:
            connection.close()

    def test_script_api_plan_preview_create_and_rollback(self) -> None:
        status, capabilities = self.request(
            "GET", "/api/ai/script/capabilities"
        )
        self.assertEqual(status, 200, capabilities)
        self.assertTrue(capabilities["features"]["script_create"])
        self.assertEqual(capabilities["gateway"]["provider"], "rule_based")

        status, plan = self.request(
            "POST",
            "/api/ai/script/plan",
            {
                "instruction": (
                    "基于 CheckSGInput.txt 生成3个用例，"
                    "变量 L2:2@2 的值依次为 1、2、3"
                ),
                "script_path": "data/api_generated.xlsx",
            },
        )
        self.assertEqual(status, 200, plan)
        session_id = plan["session_id"]

        status, preview = self.request(
            "POST",
            "/api/ai/script/preview",
            {"session_id": session_id},
        )
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview["summary"]["case_count"], 3)

        status, created = self.request(
            "POST",
            "/api/ai/script/create",
            {"session_id": session_id, "approved": True},
        )
        self.assertEqual(status, 200, created)
        self.assertEqual(created["status"], "created")
        self.assertTrue((self.workspace / "data" / "api_generated.xlsx").is_file())

        status, audit = self.request(
            "GET",
            f"/api/ai/script/audit/{session_id}",
        )
        self.assertEqual(status, 200, audit)
        self.assertEqual(audit["status"], "created")

        status, rolled_back = self.request(
            "POST",
            "/api/ai/script/rollback",
            {"session_id": session_id, "approved": True},
        )
        self.assertEqual(status, 200, rolled_back)
        self.assertEqual(rolled_back["status"], "rolled_back")
        self.assertFalse((self.workspace / "data" / "api_generated.xlsx").exists())

    def test_script_api_returns_structured_path_error(self) -> None:
        status, payload = self.request(
            "POST",
            "/api/ai/script/plan",
            {
                "intent": {
                    "software_key": "relap5",
                    "input_card": "CheckSGInput.txt",
                    "count": 1,
                    "variables": [
                        {"target": "L2:2@2", "values": ["9"]},
                    ],
                },
                "script_path": "../outside.xlsx",
            },
        )
        self.assertEqual(status, 400, payload)
        self.assertEqual(payload["code"], "invalid_script_path")


if __name__ == "__main__":
    unittest.main()
