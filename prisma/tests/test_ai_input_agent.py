from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from ai import byok
from ai.config import AIConfig
from ai.input_agent import AIAgentError, InputEditAgent
from ai.provider import ModelEdit
from common.input_deck_parser import parse_input_file
from project_store import Project
from software import SoftwareLibrary
from project_store import ProjectStore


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


class InputEditAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="prisma-ai-")
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name) / "workspace"
        (self.root / "inputs").mkdir(parents=True)
        self.deck = self.root / "inputs" / "CheckSGInput.txt"
        self.deck.write_bytes(sample_text().encode("gb18030"))
        self.project = Project(
            id="test-project",
            name="AI 测试",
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
        self.agent = InputEditAgent(self.project, self.config)

    def test_natural_language_plan_preview_apply_and_rollback(self) -> None:
        before = self.deck.read_bytes()
        plan = self.agent.plan(
            self.deck,
            instruction="把系统中的编号第2个改为9",
        )

        self.assertTrue(plan["ok"], plan)
        self.assertEqual(plan["status"], "pending_approval")
        self.assertEqual(plan["plan"]["summary"]["edit_count"], 1)
        self.assertEqual(plan["plan"]["edits"][0]["target"], "L2:2@2")
        self.assertEqual(plan["plan"]["edits"][0]["current_value"], "2")
        self.assertEqual(self.deck.read_bytes(), before)

        preview = self.agent.preview(plan["session_id"])
        self.assertIn("1 9 3 4", preview["diff"])
        self.assertEqual(self.deck.read_bytes(), before)

        with self.assertRaises(AIAgentError) as approval:
            self.agent.apply(plan["session_id"], approved=False)
        self.assertEqual(approval.exception.code, "approval_required")

        applied = self.agent.apply(plan["session_id"], approved=True)
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(
            parse_input_file(self.deck)["entries"][1]["fields"],
            ["1", "9", "3", "4"],
        )

        audit = self.agent.audit_payload(plan["session_id"])
        self.assertEqual(audit["status"], "applied")
        event_types = [event["type"] for event in audit["events"]]
        self.assertIn("planned", event_types)
        self.assertIn("previewed", event_types)
        self.assertIn("applied", event_types)
        self.assertTrue(
            (self.root / ".prisma" / "ai" / "sessions"
             / plan["session_id"] / "before.txt").is_file()
        )

        rolled_back = self.agent.rollback(plan["session_id"], approved=True)
        self.assertEqual(rolled_back["status"], "rolled_back")
        self.assertEqual(self.deck.read_bytes(), before)
        audit = self.agent.audit_payload(plan["session_id"])
        self.assertIn(
            "rolled_back",
            [event["type"] for event in audit["events"]],
        )

    def test_ambiguous_instruction_returns_candidates(self) -> None:
        with self.assertRaises(AIAgentError) as raised:
            self.agent.plan(self.deck, instruction="把系统中的编号改为9")
        error = raised.exception
        self.assertEqual(error.code, "ambiguous_candidate")
        self.assertEqual(len(error.details["candidates"]), 4)

    def test_stale_plan_is_rejected(self) -> None:
        plan = self.agent.plan(
            self.deck,
            edits=[{"target": "L2:2@2", "new_value": "9"}],
        )
        changed = self.deck.read_bytes().replace(b"1 2 3 4", b"1 5 3 4")
        self.deck.write_bytes(changed)

        with self.assertRaises(AIAgentError) as raised:
            self.agent.apply(plan["session_id"], approved=True)
        self.assertEqual(raised.exception.code, "stale_plan")
        self.assertEqual(self.deck.read_bytes(), changed)

    def test_explicit_edit_rejects_unknown_target(self) -> None:
        with self.assertRaises(AIAgentError) as raised:
            self.agent.plan(
                self.deck,
                edits=[{"target": "L99:1@99", "new_value": "1"}],
            )
        self.assertEqual(raised.exception.code, "target_not_found")

    def test_ai_edit_rejects_files_outside_inputs(self) -> None:
        outside = self.root / "outside.txt"
        outside.write_text("1 value\n", encoding="utf-8")
        with self.assertRaises(AIAgentError) as raised:
            self.agent.plan(outside, instruction="把 value 改为 2")
        self.assertEqual(raised.exception.code, "input_path_required")

    def test_model_cannot_choose_target_outside_candidates(self) -> None:
        model_agent = InputEditAgent(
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
        with patch(
            "ai.input_agent.OpenAICompatibleProvider.plan",
            return_value=[
                ModelEdit(target="L99:1@99", new_value="9", reason="越权")
            ],
        ):
            with self.assertRaises(AIAgentError) as raised:
                model_agent.plan(
                    self.deck,
                    instruction="把系统中的编号第2个改为9",
                )
        self.assertEqual(raised.exception.code, "invalid_model_target")

    def test_post_verify_failure_restores_original_file(self) -> None:
        before = self.deck.read_bytes()
        plan = self.agent.plan(
            self.deck,
            edits=[{"target": "L2:2@2", "new_value": "9"}],
        )
        with patch.object(
            self.agent,
            "_verify_applied",
            side_effect=RuntimeError("模拟复核失败"),
        ):
            with self.assertRaises(AIAgentError) as raised:
                self.agent.apply(plan["session_id"], approved=True)

        self.assertEqual(raised.exception.code, "post_verify_failed")
        self.assertEqual(self.deck.read_bytes(), before)
        audit = self.agent.audit_payload(plan["session_id"])
        self.assertEqual(audit["status"], "pending_approval")
        self.assertIn(
            "auto_rolled_back",
            [event["type"] for event in audit["events"]],
        )

    def test_rollback_requires_explicit_approval(self) -> None:
        plan = self.agent.plan(
            self.deck,
            edits=[{"target": "L2:2@2", "new_value": "9"}],
        )
        self.agent.apply(plan["session_id"], approved=True)
        applied = self.deck.read_bytes()

        with self.assertRaises(AIAgentError) as raised:
            self.agent.rollback(plan["session_id"], approved=False)
        self.assertEqual(raised.exception.code, "approval_required")
        self.assertEqual(self.deck.read_bytes(), applied)

    def test_tampered_session_path_cannot_escape_inputs(self) -> None:
        plan = self.agent.plan(
            self.deck,
            edits=[{"target": "L2:2@2", "new_value": "9"}],
        )
        audit_path = self.agent.audit.audit_path(plan["session_id"])
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        audit["path"] = "config.yaml"
        audit_path.write_text(
            json.dumps(audit, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        with self.assertRaises(AIAgentError) as raised:
            self.agent.apply(plan["session_id"], approved=True)
        self.assertEqual(raised.exception.code, "invalid_session")

    def test_ai_apply_preserves_gb18030_and_crlf(self) -> None:
        plan = self.agent.plan(
            self.deck,
            edits=[{"target": "L2:2@2", "new_value": "9"}],
        )
        self.agent.apply(plan["session_id"], approved=True)

        after = self.deck.read_bytes()
        parsed = parse_input_file(self.deck)
        self.assertEqual(parsed["summary"]["encoding"], "GB18030")
        self.assertEqual(parsed["summary"]["newline"], "CRLF")
        self.assertEqual(after.count(b"\r\n"), sample_text().count("\r\n"))
        self.assertIn("过热器钠侧", after.decode("gb18030"))


class AIApiTests(unittest.TestCase):
    def setUp(self) -> None:
        from api import server

        self.server_module = server
        self.temp_dir = tempfile.TemporaryDirectory(prefix="prisma-ai-api-")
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
            patch.object(byok, "CONNECTIONS_PATH", self.base / "ai_connections.json"),
            patch.object(byok, "_SETTINGS", None),
            patch.object(byok, "_CONNECTIONS", {}),
            patch.object(byok, "_KEYS", {}),
            patch.object(byok, "_ACTIVE_CONNECTION_ID", ""),
        ]
        for active in self.patches:
            active.start()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True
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
            "127.0.0.1", self.httpd.server_address[1], timeout=15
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

    def test_ai_api_plan_preview_and_apply(self) -> None:
        status, capabilities = self.request("GET", "/api/ai/capabilities")
        self.assertEqual(status, 200, capabilities)
        self.assertTrue(capabilities["features"]["input_edit_plan"])
        self.assertEqual(capabilities["gateway"]["provider"], "rule_based")

        status, plan = self.request(
            "POST",
            "/api/ai/input/plan",
            {
                "path": "inputs/CheckSGInput.txt",
                "instruction": "把系统中的编号第2个改为9",
            },
        )
        self.assertEqual(status, 200, plan)
        session_id = plan["session_id"]

        status, preview = self.request(
            "POST", "/api/ai/input/preview", {"session_id": session_id}
        )
        self.assertEqual(status, 200, preview)
        self.assertIn("1 9 3 4", preview["diff"])

        status, applied = self.request(
            "POST",
            "/api/ai/input/apply",
            {"session_id": session_id, "approved": True},
        )
        self.assertEqual(status, 200, applied)
        self.assertEqual(applied["status"], "applied")

        status, audit = self.request(
            "GET", f"/api/ai/audit/{session_id}"
        )
        self.assertEqual(status, 200, audit)
        self.assertEqual(audit["status"], "applied")

    def test_ai_api_rejects_path_outside_inputs(self) -> None:
        status, payload = self.request(
            "POST",
            "/api/ai/input/plan",
            {
                "path": "config.yaml",
                "instruction": "把 value 改为 2",
            },
        )
        self.assertEqual(status, 400, payload)
        self.assertEqual(payload["code"], "input_path_required")


if __name__ == "__main__":
    unittest.main()
