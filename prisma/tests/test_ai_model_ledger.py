from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai.config import AIConfig
from ai.model_ledger import (
    estimate_tokens,
    normalize_usage,
    query_model_calls,
    record_model_call,
    summarize_model_calls,
)
from ai.provider import OpenAICompatibleProvider


class FakeHTTPResponse:
    def __init__(self, payload: dict):
        self.body = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self) -> bytes:
        return self.body


class ModelLedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="prisma-model-ledger-")
        self.addCleanup(self.temp_dir.cleanup)
        self.base = Path(self.temp_dir.name)
        self.ledger = self.base / ".prisma" / "ai" / "model_calls.jsonl"

    def test_usage_normalization_and_token_estimate(self) -> None:
        self.assertEqual(estimate_tokens(""), 0)
        self.assertGreater(estimate_tokens("中文 mixed content"), 0)
        self.assertEqual(
            normalize_usage({
                "prompt_tokens": 12,
                "completion_tokens": 4,
                "total_tokens": 16,
            }),
            {
                "input_tokens": 12,
                "output_tokens": 4,
                "total_tokens": 16,
            },
        )
        self.assertEqual(
            normalize_usage({
                "input_tokens": 7,
                "output_tokens": 3,
            }),
            {
                "input_tokens": 7,
                "output_tokens": 3,
                "total_tokens": 10,
            },
        )
        self.assertEqual(normalize_usage({"usage": "invalid"}), {})

    def test_records_are_append_only_and_never_store_content_or_secrets(self) -> None:
        result = record_model_call(self.ledger, {
            "created_at": "2025-01-01T00:00:00+00:00",
            "scenario": "input_plan",
            "provider": "openai_compatible",
            "model": "safe-model",
            "session_id": "ag-safe",
            "turn_id": "turn-safe",
            "input_chars": 120,
            "output_chars": 30,
            "input_tokens": 18,
            "output_tokens": 5,
            "total_tokens": 23,
            "token_source": "provider",
            "duration_ms": 42,
            "ok": True,
            "tool_call_count": 2,
            "prompt": "do not persist this prompt",
            "response": "do not persist this answer",
            "api_key": "top-secret",
            "authorization": "Bearer top-secret",
        })

        self.assertTrue(result["ok"])
        raw = self.ledger.read_text(encoding="utf-8")
        self.assertNotIn("do not persist", raw)
        self.assertNotIn("top-secret", raw)
        saved = json.loads(raw.strip())
        self.assertEqual(saved["scenario"], "input_plan")
        self.assertEqual(saved["tool_call_count"], 2)
        self.assertNotIn("prompt", saved)
        self.assertNotIn("api_key", saved)

    def test_query_filtering_and_aggregate_summary(self) -> None:
        record_model_call(self.ledger, {
            "created_at": "2025-01-01T00:00:00+00:00",
            "scenario": "input_plan",
            "model": "input-model",
            "session_id": "ag-input",
            "input_tokens": 10,
            "output_tokens": 5,
            "total_tokens": 15,
            "duration_ms": 100,
            "ok": True,
        })
        record_model_call(self.ledger, {
            "created_at": "2025-01-02T00:00:00+00:00",
            "scenario": "agent_turn",
            "model": "agent-model",
            "session_id": "ag-agent",
            "input_tokens": 20,
            "output_tokens": 7,
            "total_tokens": 27,
            "duration_ms": 300,
            "ok": False,
            "error_code": "provider_rate_limited",
        })
        with self.ledger.open("a", encoding="utf-8") as handle:
            handle.write("{malformed json\n")

        calls = query_model_calls(self.ledger)
        self.assertEqual(
            [item["scenario"] for item in calls],
            ["agent_turn", "input_plan"],
        )
        self.assertEqual(
            [
                item["session_id"]
                for item in query_model_calls(
                    self.ledger,
                    scenario="input_plan",
                )
            ],
            ["ag-input"],
        )
        self.assertEqual(
            [
                item["session_id"]
                for item in query_model_calls(
                    self.ledger,
                    session_id="ag-agent",
                )
            ],
            ["ag-agent"],
        )

        summary = summarize_model_calls(self.ledger)
        self.assertEqual(summary["total"]["calls"], 2)
        self.assertEqual(summary["total"]["successes"], 1)
        self.assertEqual(summary["total"]["failures"], 1)
        self.assertEqual(summary["total"]["total_tokens"], 42)
        self.assertEqual(summary["total"]["average_duration_ms"], 200)
        self.assertEqual(summary["total"]["success_rate"], 0.5)
        self.assertIn("agent_turn", summary["by_scenario"])
        self.assertIn("ag-input", summary["by_session"])

    def test_provider_chat_records_usage_metadata_without_prompt_secret(self) -> None:
        config = AIConfig(
            provider="openai_compatible",
            base_url="https://provider.example/v1",
            model="ledger-model",
            api_key_value="provider-secret",
            timeout_sec=5,
            config_path=str(self.base / "config" / "ai.yaml"),
        )
        provider = OpenAICompatibleProvider(config, ledger_path=self.ledger)
        response = FakeHTTPResponse({
            "choices": [{
                "message": {
                    "content": "<analysis>hidden</analysis>最终回答",
                },
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": 11,
                "completion_tokens": 6,
                "total_tokens": 17,
            },
        })

        with patch(
            "ai.provider.urllib.request.urlopen",
            return_value=response,
        ):
            result = provider.chat(
                [{"role": "user", "content": "private prompt text"}],
                scenario="agent_turn",
                session_id="ag-ledger",
                turn_id="turn-ledger",
            )

        self.assertEqual(result["content"], "最终回答")
        calls = query_model_calls(
            self.ledger,
            session_id="ag-ledger",
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["scenario"], "agent_turn")
        self.assertEqual(calls[0]["turn_id"], "turn-ledger")
        self.assertEqual(calls[0]["total_tokens"], 17)
        self.assertEqual(calls[0]["token_source"], "provider")
        raw = self.ledger.read_text(encoding="utf-8")
        self.assertNotIn("private prompt text", raw)
        self.assertNotIn("provider-secret", raw)
        self.assertNotIn("hidden", raw)


if __name__ == "__main__":
    unittest.main()
