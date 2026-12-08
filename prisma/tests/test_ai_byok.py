from __future__ import annotations

import http.client
import json
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import ai.byok as byok
from ai.byok import (
    AIConfig,
    apply_runtime_override,
    build_test_config,
    clear_byok,
    get_byok,
    get_byok_public,
    set_byok,
)
from ai.provider import OpenAICompatibleProvider


class MockChatHandler(BaseHTTPRequestHandler):
    requests: list[dict] = []
    response_status = 200
    response_text = "OK"

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            payload = {}
        type(self).requests.append({
            "authorization": self.headers.get("Authorization"),
            "payload": payload,
            "path": self.path,
        })
        if type(self).response_status >= 400:
            body = json.dumps({
                "error": {"message": "mock provider failure"},
            }).encode("utf-8")
            self.send_response(type(self).response_status)
        else:
            body = json.dumps({
                "choices": [{
                    "message": {"content": type(self).response_text},
                }],
            }).encode("utf-8")
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        type(self).requests.append({
            "authorization": self.headers.get("Authorization"),
            "payload": {},
            "path": self.path,
        })
        if self.path.endswith("/models"):
            body = json.dumps({
                "data": [
                    {"id": "zeta-model"},
                    {"id": "alpha-model"},
                    {"id": "alpha-model"},
                ],
            }).encode("utf-8")
            self.send_response(200)
        else:
            body = json.dumps({"error": "not found"}).encode("utf-8")
            self.send_response(404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


class BYOKSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        from api import server

        clear_byok()
        byok._CONNECTIONS = {}
        byok._KEYS = {}
        byok._ACTIVE_CONNECTION_ID = ""
        self.connection_dir = Path(tempfile.mkdtemp(prefix="prisma-ai-connections-"))
        self.connection_file = self.connection_dir / "ai_connections.json"
        self.patches = [
            patch.object(byok, "CONNECTIONS_PATH", self.connection_file),
        ]
        for active in self.patches:
            active.start()
        MockChatHandler.requests = []
        MockChatHandler.response_status = 200
        MockChatHandler.response_text = "OK"
        self.server_module = server
        self.mock_httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), MockChatHandler
        )
        self.mock_thread = threading.Thread(
            target=self.mock_httpd.serve_forever, daemon=True
        )
        self.mock_thread.start()
        self.base_url = (
            f"http://127.0.0.1:{self.mock_httpd.server_address[1]}/v1"
        )
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True
        )
        self.thread.start()

    def tearDown(self) -> None:
        for httpd, thread in (
            (self.httpd, self.thread),
            (self.mock_httpd, self.mock_thread),
        ):
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)
        clear_byok()
        for active in reversed(self.patches):
            active.stop()
        shutil.rmtree(self.connection_dir, ignore_errors=True)

    def request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        headers: dict | None = None,
    ):
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.httpd.server_address[1], timeout=15
        )
        try:
            body = json.dumps(payload).encode("utf-8") if payload is not None else None
            request_headers = dict(headers or {})
            if body is not None:
                request_headers.setdefault("Content-Type", "application/json")
            connection.request(
                method, path, body=body, headers=request_headers
            )
            response = connection.getresponse()
            raw = response.read().decode("utf-8") or "{}"
            data = json.loads(raw)
            return response.status, data, dict(response.getheaders()), raw
        finally:
            connection.close()

    def save_settings(
        self,
        *,
        model: str = "mock-model",
        api_key: str = "secret-value",
    ):
        return self.request(
            "POST",
            "/api/ai/settings/save",
            {
                "base_url": self.base_url,
                "model": model,
                "api_key": api_key,
                "timeout_sec": 17,
            },
        )

    def test_save_get_reuse_and_clear_never_return_secret(self) -> None:
        status, saved, _, raw = self.save_settings()
        self.assertEqual(status, 200, saved)
        self.assertNotIn("secret-value", raw)
        self.assertNotIn("api_key", saved["settings"])
        self.assertTrue(saved["settings"]["configured"])
        self.assertTrue(saved["settings"]["api_key_configured"])
        self.assertEqual(saved["settings"]["credential_storage"], "process_memory")
        self.assertFalse(saved["settings"]["persisted"])

        status, updated, _, raw = self.save_settings(
            model="replacement-model",
            api_key="",
        )
        self.assertEqual(status, 200, updated)
        self.assertNotIn("secret-value", raw)
        self.assertEqual(get_byok().api_key, "secret-value")
        self.assertEqual(get_byok().model, "replacement-model")

        status, loaded, _, raw = self.request("GET", "/api/ai/settings")
        self.assertEqual(status, 200, loaded)
        self.assertNotIn("secret-value", raw)
        self.assertEqual(loaded["settings"]["base_url"], self.base_url)

        status, cleared, _, _ = self.request(
            "POST", "/api/ai/settings/clear", {}
        )
        self.assertEqual(status, 200, cleared)
        self.assertFalse(cleared["settings"]["configured"])
        self.assertIsNone(get_byok())

    def test_unsaved_test_uses_form_values_without_changing_saved_settings(self) -> None:
        status, saved, _, _ = self.save_settings(
            model="saved-model",
            api_key="saved-secret",
        )
        self.assertEqual(status, 200, saved)

        status, tested, _, raw = self.request(
            "POST",
            "/api/ai/settings/test",
            {
                "base_url": self.base_url,
                "model": "test-model",
                "api_key": "test-secret",
                "timeout_sec": 12,
            },
        )
        self.assertEqual(status, 200, tested)
        self.assertNotIn("test-secret", raw)
        self.assertEqual(tested["test"]["model"], "test-model")
        self.assertEqual(MockChatHandler.requests[-1]["authorization"], "Bearer test-secret")
        self.assertEqual(
            MockChatHandler.requests[-1]["payload"]["model"], "test-model"
        )
        self.assertEqual(get_byok().model, "saved-model")
        self.assertEqual(get_byok().api_key, "saved-secret")

        config = build_test_config(
            base_url=self.base_url,
            model="reuse-model",
            api_key="",
            timeout_sec=9,
            keep_existing_key=True,
        )
        OpenAICompatibleProvider(config).test_connection()
        self.assertEqual(
            MockChatHandler.requests[-1]["authorization"], "Bearer saved-secret"
        )
        self.assertEqual(get_byok().model, "saved-model")
        self.assertEqual(get_byok().timeout_sec, 17)

    def test_origin_guard_and_preflight(self) -> None:
        status, payload, headers, _ = self.request(
            "GET", "/api/ai/settings"
        )
        self.assertEqual(status, 200, payload)
        self.assertNotIn("Access-Control-Allow-Origin", headers)

        allowed = "http://127.0.0.1:18081"
        status, payload, headers, _ = self.request(
            "GET", "/api/ai/settings", headers={"Origin": allowed}
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(headers["Access-Control-Allow-Origin"], allowed)
        self.assertEqual(headers["Vary"], "Origin")

        status, payload, headers, _ = self.request(
            "OPTIONS",
            "/api/ai/settings",
            headers={"Origin": allowed},
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(headers["Access-Control-Allow-Origin"], allowed)

        status, payload, headers, _ = self.request(
            "GET",
            "/api/ai/settings",
            headers={"Origin": "https://example.invalid"},
        )
        self.assertEqual(status, 403, payload)
        self.assertEqual(payload["code"], "origin_not_allowed")
        self.assertNotIn("Access-Control-Allow-Origin", headers)

        status, payload, headers, _ = self.request(
            "OPTIONS",
            "/api/ai/settings",
            headers={"Origin": "https://example.invalid"},
        )
        self.assertEqual(status, 403, payload)
        self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_provider_failure_returns_502_without_secret(self) -> None:
        MockChatHandler.response_status = 500
        status, payload, _, raw = self.request(
            "POST",
            "/api/ai/settings/test",
            {
                "base_url": self.base_url,
                "model": "failing-model",
                "api_key": "failure-secret",
                "timeout_sec": 8,
            },
        )
        self.assertEqual(status, 502, payload)
        self.assertEqual(payload["code"], "provider_http_error")
        self.assertEqual(payload["details"]["upstream_status"], 500)
        self.assertNotIn("failure-secret", raw)

    def test_provider_rate_limit_preserves_429_without_secret(self) -> None:
        MockChatHandler.response_status = 429
        status, payload, _, raw = self.request(
            "POST",
            "/api/ai/settings/test",
            {
                "base_url": self.base_url,
                "model": "limited-model",
                "api_key": "rate-limit-secret",
                "timeout_sec": 8,
            },
        )
        self.assertEqual(status, 429, payload)
        self.assertEqual(payload["code"], "provider_rate_limited")
        self.assertEqual(payload["details"]["upstream_status"], 429)
        self.assertNotIn("rate-limit-secret", raw)

    def test_public_settings_never_include_key(self) -> None:
        set_byok(
            base_url=self.base_url,
            model="public-model",
            api_key="public-secret",
            timeout_sec=20,
        )
        payload = get_byok_public()
        self.assertNotIn("api_key", payload)
        self.assertNotIn("public-secret", json.dumps(payload))

    def test_timeout_accepts_up_to_one_hour_and_rejects_larger(self) -> None:
        status, saved, _, _ = self.request(
            "POST",
            "/api/ai/settings/save",
            {
                "base_url": self.base_url,
                "model": "slow-model",
                "api_key": "slow-secret",
                "timeout_sec": 3600,
            },
        )
        self.assertEqual(status, 200, saved)
        self.assertEqual(get_byok().timeout_sec, 3600)

        status, rejected, _, _ = self.request(
            "POST",
            "/api/ai/settings/save",
            {
                "base_url": self.base_url,
                "model": "slow-model",
                "api_key": "slow-secret",
                "timeout_sec": 3601,
            },
        )
        self.assertEqual(status, 400, rejected)
        self.assertEqual(rejected["code"], "invalid_timeout")
        self.assertIn("3600", rejected["error"])

    def test_multiple_connections_persist_and_only_one_is_active(self) -> None:
        first = self.request(
            "POST",
            "/api/ai/connections/save",
            {
                "connection": {
                    "name": "主模型",
                    "base_url": self.base_url,
                    "model": "first-model",
                    "api_key": "first-secret",
                    "timeout_sec": 17,
                }
            },
        )
        self.assertEqual(first[0], 200, first[1])
        self.assertNotIn("first-secret", first[3])
        self.assertEqual(first[1]["active_id"], "主模型")

        second = self.request(
            "POST",
            "/api/ai/connections/save",
            {
                "connection": {
                    "name": "备用模型",
                    "base_url": self.base_url,
                    "model": "second-model",
                    "api_key": "second-secret",
                    "timeout_sec": 18,
                }
            },
        )
        self.assertEqual(second[0], 200, second[1])
        self.assertNotIn("second-secret", second[3])
        self.assertEqual(second[1]["active_id"], "备用模型")
        self.assertEqual(len(second[1]["connections"]), 2)
        self.assertEqual(get_byok().model, "second-model")

        switched = self.request(
            "POST",
            "/api/ai/connections/activate",
            {"id": "主模型"},
        )
        self.assertEqual(switched[0], 200, switched[1])
        self.assertEqual(get_byok().model, "first-model")
        self.assertEqual(get_byok().api_key, "first-secret")

        listed = self.request("GET", "/api/ai/connections")
        self.assertEqual(listed[0], 200, listed[1])
        self.assertNotIn("first-secret", listed[3])
        self.assertNotIn("second-secret", listed[3])

    def test_active_connection_restores_after_restart_without_key(self) -> None:
        saved = self.request(
            "POST",
            "/api/ai/connections/save",
            {
                "connection": {
                    "name": "重启恢复",
                    "base_url": self.base_url,
                    "model": "restored-model",
                    "api_key": "memory-only-secret",
                    "timeout_sec": 23,
                }
            },
        )
        self.assertEqual(saved[0], 200, saved[1])

        # Simulate a new backend process: persisted connections remain, while
        # process-local settings and API keys disappear.
        byok._SETTINGS = None
        byok._CONNECTIONS = {}
        byok._KEYS = {}
        byok._ACTIVE_CONNECTION_ID = ""

        public = get_byok_public()
        self.assertTrue(public["configured"])
        self.assertEqual(public["base_url"], self.base_url)
        self.assertEqual(public["model"], "restored-model")
        self.assertEqual(public["timeout_sec"], 23)
        self.assertFalse(public["api_key_configured"])

        store = byok.connection_store_public()
        self.assertEqual(store["active_id"], "重启恢复")
        self.assertEqual(
            [item["id"] for item in store["connections"] if item["active"]],
            ["重启恢复"],
        )

        config = apply_runtime_override(AIConfig(provider="auto"))
        self.assertTrue(config.model_ready)
        self.assertEqual(config.model, "restored-model")
        self.assertEqual(config.api_key, "")

    def test_models_are_fetched_from_openai_compatible_endpoint(self) -> None:
        status, payload, _, raw = self.request(
            "POST",
            "/api/ai/connections/models",
            {
                "connection": {
                    "base_url": self.base_url,
                    "model": "",
                    "api_key": "list-secret",
                    "timeout_sec": 10,
                }
            },
        )
        self.assertEqual(status, 200, payload)
        self.assertNotIn("list-secret", raw)
        self.assertEqual(payload["models"], ["alpha-model", "zeta-model"])
        self.assertEqual(
            MockChatHandler.requests[-1]["authorization"],
            "Bearer list-secret",
        )

    def test_models_reuse_saved_connection_key_when_model_is_empty(self) -> None:
        saved = self.request(
            "POST",
            "/api/ai/connections/save",
            {
                "connection": {
                    "name": "列表连接",
                    "base_url": self.base_url,
                    "model": "saved-model",
                    "api_key": "saved-list-secret",
                    "timeout_sec": 10,
                }
            },
        )
        self.assertEqual(saved[0], 200, saved[1])

        status, payload, _, raw = self.request(
            "POST",
            "/api/ai/connections/models",
            {
                "connection": {
                    "id": "列表连接",
                    "base_url": self.base_url,
                    "model": "",
                    "api_key": "",
                    "timeout_sec": 10,
                }
            },
        )
        self.assertEqual(status, 200, payload)
        self.assertNotIn("saved-list-secret", raw)
        self.assertEqual(payload["models"], ["alpha-model", "zeta-model"])
        self.assertEqual(
            MockChatHandler.requests[-1]["authorization"],
            "Bearer saved-list-secret",
        )


if __name__ == "__main__":
    unittest.main()
