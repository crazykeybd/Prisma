from __future__ import annotations

import hashlib
import http.client
import io
import json
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import yaml
from openpyxl import load_workbook

from ai.skills import SkillError, available_skills, require_skill, seed_default_skills
from ai.workflow_agent import WorkflowAgent, WorkflowAgentError, _script_bytes
from common.results import ExecutionSummary
from project_store import ProjectStore
from software import SoftwareLibrary


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def successful_summary(run_id: str = "workflow-test-run") -> ExecutionSummary:
    return ExecutionSummary(
        results={"WF-01": True},
        outcomes={},
        run_id=run_id,
        started_at="2026-12-02T00:00:00+00:00",
        finished_at="2026-12-02T00:00:01+00:00",
    )


class WorkflowAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="prisma-ai-workflow-")
        self.addCleanup(self.temp_dir.cleanup)
        self.base = Path(self.temp_dir.name)
        self.library = SoftwareLibrary(self.base / "software-library")
        self.store = ProjectStore(
            self.base / "projects",
            software_library=self.library,
            workspace_root=self.base / "workspace",
        )
        self.project = self.store.create("workflow-agent", "nusolsyslmr")
        self.store.set_active(self.project.id)
        self.agent = WorkflowAgent(self.project, self.library)
        self.input_bytes = (self.project.root / "inputs" / "indta.i").read_bytes()
        self.config_bytes = (self.project.root / "config.yaml").read_bytes()

    def plan(self, **overrides):
        intent = {
            "input_card": "indta.i",
            "count": 1,
            "prefix": "WF",
            "run_dir_template": "test_cases/{case}",
        }
        intent.update(overrides)
        return self.agent.plan(intent=intent, run_mode="simulate")

    def apply(self, session_id: str):
        return self.agent.apply(
            session_id,
            approvals={
                "script": True,
                "result_table": True,
                "config_snapshot": True,
            },
        )

    def wait_for_terminal_status(self, session_id: str) -> dict:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = self.agent.status(session_id)
            if status["status"] in {"succeeded", "failed"}:
                return status
            time.sleep(0.01)
        self.fail(f"workflow did not finish: {self.agent.status(session_id)}")

    def test_skill_registry_is_allowlisted_and_does_not_expose_paths(self) -> None:
        capabilities = self.agent.capabilities()
        skills = capabilities["skills"]

        self.assertEqual(capabilities["default_skill_id"], "nusolsys-lmr-workflow")
        self.assertEqual(
            [skill["id"] for skill in skills],
            ["nusolsys-lmr-workflow"],
        )
        self.assertEqual(
            set(skills[0]),
            {
                "id",
                "name",
                "version",
                "description",
                "software_keys",
                "capabilities",
                "read_only",
                "sha256",
            },
        )
        self.assertNotIn(str(self.base), json.dumps(capabilities, ensure_ascii=False))
        self.assertTrue(capabilities["safety"]["server_registry_only"])
        self.assertTrue(capabilities["safety"]["user_editable_skill_folder"])
        self.assertTrue(capabilities["safety"]["model_cannot_supply_paths"])
        self.assertTrue(capabilities["safety"]["model_cannot_read_skill_files"])
        self.assertTrue(capabilities["safety"]["model_cannot_modify_skill_files"])
        self.assertTrue(capabilities["safety"]["model_cannot_execute_skill_scripts"])
        self.assertEqual(len(available_skills(self.project)), 1)

        self.assertEqual(
            require_skill(self.project, "nusolsys-lmr-workflow").id,
            "nusolsys-lmr-workflow",
        )
        with self.assertRaises(SkillError) as not_applicable:
            require_skill(self.project, "relap5-test-workflow")
        self.assertEqual(not_applicable.exception.code, "skill_not_applicable")

        with self.assertRaises(SkillError) as unknown:
            require_skill(self.project, "unknown-local-skill")
        self.assertEqual(unknown.exception.code, "skill_not_found")

    def test_generated_workbook_has_deterministic_core_properties(self) -> None:
        script = _script_bytes([{"no": "WF-01", "rows": [["a"]]}])
        with ZipFile(io.BytesIO(script), "r") as archive:
            core = ET.fromstring(archive.read("docProps/core.xml"))
        namespaces = {"dcterms": "http://purl.org/dc/terms/"}
        for field in ("created", "modified"):
            self.assertEqual(
                core.find(f"dcterms:{field}", namespaces).text,
                "2000-01-01T00:00:00Z",
            )

    def test_apply_requires_each_of_three_approvals(self) -> None:
        plan = self.plan()

        with self.assertRaises(WorkflowAgentError) as raised:
            self.agent.apply(
                plan["session_id"],
                approvals={"script": True, "result_table": True},
            )

        self.assertEqual(raised.exception.code, "approval_required")
        self.assertEqual(
            raised.exception.details["missing"],
            ["config_snapshot"],
        )
        self.assertEqual(self.agent.status(plan["session_id"])["status"], "pending_approval")

    def test_each_execution_requires_separate_approval(self) -> None:
        plan = self.plan()
        self.apply(plan["session_id"])

        with self.assertRaises(WorkflowAgentError) as raised:
            self.agent.run(plan["session_id"], execution_approved=False)

        self.assertEqual(raised.exception.code, "execution_approval_required")
        status = self.agent.status(plan["session_id"])
        self.assertEqual(status["status"], "applied")
        self.assertEqual(status["attempts"], [])

    def test_success_records_result_hash_then_supports_diagnosis_and_rollback(self) -> None:
        plan = self.plan()
        self.apply(plan["session_id"])
        applied = self.agent.audit(plan["session_id"])["applied"]

        def executor(**kwargs):
            config = yaml.safe_load(
                Path(kwargs["config_path"]).read_text(encoding="utf-8")
            )
            result_path = (
                self.project.root / str(config["checkConfigPath"])
            ).resolve()
            workbook = load_workbook(result_path)
            try:
                workbook.active.cell(2, 3).value = "mock actual"
                workbook.save(result_path)
            finally:
                workbook.close()
            return successful_summary()

        started = self.agent.run(
            plan["session_id"],
            execution_approved=True,
            executor=executor,
        )
        self.assertEqual(started["status"], "running")

        status = self.wait_for_terminal_status(plan["session_id"])
        self.assertEqual(status["status"], "succeeded")
        result_path = (
            self.project.root / status["summary"]["result_path"]
        ).resolve()
        result_hash = sha256(result_path.read_bytes())
        self.assertEqual(status["last_execution"]["result_table"], result_hash)
        self.assertNotEqual(result_hash, applied["result_table"])

        diagnosis = self.agent.diagnose(plan["session_id"])
        self.assertTrue(diagnosis["ok"])
        self.assertEqual(diagnosis["diagnoses"], [])

        rolled_back = self.agent.rollback(plan["session_id"], approved=True)
        self.assertEqual(rolled_back["status"], "rolled_back")
        for artifact in plan["summary"]["script_path"], plan["summary"]["result_path"]:
            self.assertFalse((self.project.root / artifact).exists())
        self.assertFalse(
            (
                self.project.root
                / ".prisma"
                / "ai"
                / "workflows"
                / plan["session_id"]
                / "config.yaml"
            ).exists()
        )
        self.assertEqual(
            (self.project.root / "inputs" / "indta.i").read_bytes(),
            self.input_bytes,
        )
        self.assertEqual(
            (self.project.root / "config.yaml").read_bytes(),
            self.config_bytes,
        )

        audit = self.agent.audit(plan["session_id"])
        self.assertEqual(audit["status"], "rolled_back")
        event_types = [event["type"] for event in audit["events"]]
        for event_type in (
            "planned",
            "applied",
            "run_approved",
            "succeeded",
            "diagnosed",
            "rolled_back",
        ):
            self.assertIn(event_type, event_types)

    def test_tampered_result_table_cannot_be_run_again(self) -> None:
        plan = self.plan()
        self.apply(plan["session_id"])
        self.agent.run(
            plan["session_id"],
            execution_approved=True,
            executor=lambda **kwargs: successful_summary("first-run"),
        )
        status = self.wait_for_terminal_status(plan["session_id"])
        self.assertEqual(status["status"], "succeeded")

        result_path = (
            self.project.root / status["summary"]["result_path"]
        ).resolve()
        result_path.write_bytes(result_path.read_bytes() + b"tampered")

        with self.assertRaises(WorkflowAgentError) as raised:
            self.agent.run(
                plan["session_id"],
                execution_approved=True,
                executor=lambda **kwargs: successful_summary("second-run"),
            )

        self.assertEqual(raised.exception.code, "stale_workflow")
        self.assertEqual(len(self.agent.status(plan["session_id"])["attempts"]), 1)


class WorkflowAIApiTests(unittest.TestCase):
    def setUp(self) -> None:
        from api import server

        self.server_module = server
        self.temp_dir = tempfile.TemporaryDirectory(prefix="prisma-ai-workflow-api-")
        self.addCleanup(self.temp_dir.cleanup)
        self.base = Path(self.temp_dir.name)
        self.skills_dir = self.base / "skills"
        seed_default_skills(self.skills_dir)
        self.library = SoftwareLibrary(self.base / "software-library")
        self.store = ProjectStore(
            self.base / "projects",
            software_library=self.library,
            workspace_root=self.base / "workspace",
        )
        self.project = self.store.create("workflow-api", "nusolsyslmr")
        self.store.set_active(self.project.id)
        self.state = {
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
        self.patches = [
            patch("ai.skills.SKILLS_DIR", self.skills_dir),
            patch.object(server, "SOFTWARE_LIBRARY", self.library),
            patch.object(server, "STORE", self.store),
            patch.object(server, "STATE", self.state),
            patch.object(server, "LOCK", threading.Lock()),
            patch(
                "ai.workflow_agent.execute_testcase",
                side_effect=lambda **kwargs: successful_summary("api-run"),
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
        for active in reversed(self.patches):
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

    def wait_for_api_status(self, session_id: str) -> dict:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status, payload = self.request(
                "GET",
                "/api/ai/workflow/status?session_id=" + session_id,
            )
            self.assertEqual(status, 200, payload)
            if payload["status"] in {"succeeded", "failed"}:
                return payload
            time.sleep(0.01)
        self.fail(f"workflow API did not finish: {session_id}")

    def test_all_workflow_routes_with_approvals_and_audit(self) -> None:
        status, capabilities = self.request(
            "GET",
            "/api/ai/workflow/capabilities",
        )
        self.assertEqual(status, 200, capabilities)
        self.assertEqual(
            capabilities["default_skill_id"],
            "nusolsys-lmr-workflow",
        )

        status, plan = self.request(
            "POST",
            "/api/ai/workflow/plan",
            {
                "skill_id": "nusolsys-lmr-workflow",
                "run_mode": "simulate",
                "intent": {
                    "input_card": "indta.i",
                    "count": 1,
                    "prefix": "API",
                    "run_dir_template": "test_cases/{case}",
                },
            },
        )
        self.assertEqual(status, 200, plan)
        session_id = plan["session_id"]

        status, rejected = self.request(
            "POST",
            "/api/ai/workflow/apply",
            {
                "session_id": session_id,
                "approvals": {"script": True},
            },
        )
        self.assertEqual(status, 400, rejected)
        self.assertEqual(rejected["code"], "approval_required")

        status, applied = self.request(
            "POST",
            "/api/ai/workflow/apply",
            {
                "session_id": session_id,
                "approvals": {
                    "script": True,
                    "result_table": True,
                    "config_snapshot": True,
                },
            },
        )
        self.assertEqual(status, 200, applied)
        self.assertEqual(applied["status"], "applied")

        status, rejected_run = self.request(
            "POST",
            "/api/ai/workflow/run",
            {"session_id": session_id, "execution_approved": False},
        )
        self.assertEqual(status, 400, rejected_run)
        self.assertEqual(rejected_run["code"], "execution_approval_required")

        status, started = self.request(
            "POST",
            "/api/ai/workflow/run",
            {"session_id": session_id, "execution_approved": True},
        )
        self.assertEqual(status, 200, started)
        self.assertEqual(started["status"], "running")

        completed = self.wait_for_api_status(session_id)
        self.assertEqual(completed["status"], "succeeded")

        status, diagnosis = self.request(
            "POST",
            "/api/ai/workflow/diagnose",
            {"session_id": session_id},
        )
        self.assertEqual(status, 200, diagnosis)
        self.assertEqual(diagnosis["diagnoses"], [])

        status, audit = self.request(
            "GET",
            f"/api/ai/workflow/audit/{session_id}",
        )
        self.assertEqual(status, 200, audit)
        self.assertEqual(audit["status"], "succeeded")
        self.assertIn(
            "diagnosed",
            [event["type"] for event in audit["events"]],
        )

        status, rejected_rollback = self.request(
            "POST",
            "/api/ai/workflow/rollback",
            {"session_id": session_id, "approved": False},
        )
        self.assertEqual(status, 400, rejected_rollback)
        self.assertEqual(rejected_rollback["code"], "approval_required")

        status, rolled_back = self.request(
            "POST",
            "/api/ai/workflow/rollback",
            {"session_id": session_id, "approved": True},
        )
        self.assertEqual(status, 200, rolled_back)
        self.assertEqual(rolled_back["status"], "rolled_back")
        self.assertFalse(
            (self.project.root / plan["summary"]["script_path"]).exists()
        )
        self.assertFalse(
            (self.project.root / plan["summary"]["result_path"]).exists()
        )

    def test_skill_management_routes_support_crud_and_export(self) -> None:
        status, payload = self.request("GET", "/api/ai/skills")
        self.assertEqual(status, 200, payload)
        self.assertIn("nusolsys-lmr-workflow", [
            item["id"] for item in payload["skills"]
        ])

        manifest = {
            "schema_version": 1,
            "id": "api-custom-workflow",
            "name": "API 自定义 Skill",
            "version": "1.0.0",
            "description": "接口验证",
            "software_keys": ["nusolsyslmr"],
            "capabilities": ["plan", "apply", "run", "status", "diagnose", "rollback", "audit"],
            "enabled": True,
        }
        status, saved = self.request(
            "POST",
            "/api/ai/skills/save",
            {"manifest": manifest},
        )
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved["skill"]["id"], "api-custom-workflow")
        self.assertEqual(saved["skill"]["name"], "API 自定义 Skill")

        renamed = dict(manifest, name="改名后的 Skill")
        status, renamed_payload = self.request(
            "POST",
            "/api/ai/skills/save",
            {"manifest": renamed, "original_id": "api-custom-workflow"},
        )
        self.assertEqual(status, 200, renamed_payload)
        self.assertEqual(renamed_payload["skill"]["id"], "api-custom-workflow")
        self.assertEqual(renamed_payload["skill"]["name"], "改名后的 Skill")

        status, exported = self.request(
            "GET",
            "/api/ai/skills/export/api-custom-workflow",
        )
        self.assertEqual(status, 200, exported)
        self.assertEqual(exported["manifest"]["id"], "api-custom-workflow")

        status, imported = self.request(
            "POST",
            "/api/ai/skills/import",
            {"manifest": {**manifest, "name": "导入后的 Skill"}},
        )
        self.assertEqual(status, 200, imported)
        self.assertIn(
            "导入后的 Skill",
            [item["name"] for item in imported["skills"]],
        )

        status, deleted = self.request(
            "POST",
            "/api/ai/skills/delete",
            {"id": "api-custom-workflow"},
        )
        self.assertEqual(status, 200, deleted)
        self.assertNotIn(
            "api-custom-workflow",
            [item["id"] for item in deleted["skills"]],
        )


if __name__ == "__main__":
    unittest.main()
