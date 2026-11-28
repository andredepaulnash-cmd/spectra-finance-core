"""Secure credential storage and strict $0 desktop Intelligence configuration."""
from __future__ import annotations

import json
import os
import stat
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from spectra_alpha2 import desktop, intelligence

TEST_KEY = "sk-or-v1-phase19-test-credential-not-real"


def fake_catalog():
    return {"data": [
        {
            "id": model_id, "name": model_id, "context_length": 32768,
            "max_completion_tokens": 4096, "input_modalities": ["text"],
            "supported_parameters": ["tools", "tool_choice", "structured_outputs",
                                     "reasoning", "response_format"],
            "pricing": {"prompt": "0", "completion": "0"},
        }
        for model_id in sorted(desktop.APPROVED_FREE_MODELS)
    ]}


class IntelligenceConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.environ.get("TMPDIR", "/tmp")) / "spectra-intel-tests"
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.config_dir = self.tmp / "config"
        self._patches = [
            patch.object(desktop, "INTELLIGENCE_DIR", self.config_dir),
            patch.object(desktop, "INTELLIGENCE_CONFIG_FILE", self.config_dir / "intelligence.json"),
            patch.object(desktop, "FALLBACK_KEY_FILE", self.config_dir / "openrouter.key"),
            patch.object(desktop, "_secret_tool", return_value=None),
            patch.dict(os.environ, {"OPENROUTER_API_KEY": "", "SPECTRA_INTELLIGENCE_MODEL": ""}),
        ]
        for item in self._patches:
            item.start()
        desktop.ORCHESTRATOR = None
        self._saved_orchestrator = desktop.ORCHESTRATOR
        for path in (self.config_dir / "openrouter.key", self.config_dir / "intelligence.json",
                     self.config_dir / "intelligence_metrics.json"):
            path.unlink(missing_ok=True)

    def tearDown(self):
        desktop.ORCHESTRATOR = None
        for item in reversed(self._patches):
            item.stop()

    def test_secure_credential_save_read_remove(self):
        result = desktop._save_api_key(TEST_KEY)
        self.assertTrue(result["ok"])
        self.assertEqual(result["backend"], "private-file")
        key_path = self.config_dir / "openrouter.key"
        self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.config_dir.stat().st_mode), 0o700)
        key, source = desktop._read_api_key()
        self.assertEqual((key, source), (TEST_KEY, "private-file"))
        self.assertTrue(desktop._remove_api_key()["ok"])
        self.assertIsNone(desktop._read_api_key()[0])

    def test_empty_credential_is_rejected(self):
        result = desktop._save_api_key("   ")
        self.assertFalse(result["ok"])
        self.assertFalse((self.config_dir / "openrouter.key").exists())

    def test_config_payload_never_contains_credential(self):
        desktop._save_api_key(TEST_KEY)
        payload = desktop.intelligence_config_payload()
        self.assertTrue(payload["configured"])
        self.assertIsNone(payload["api_key_value"])
        self.assertNotIn(TEST_KEY, json.dumps(payload))
        self.assertTrue(payload["automatic_selection"])
        self.assertTrue(payload["strict_zero_policy"])
        self.assertTrue(payload["policy"]["pricing_verified_before_execution"])

    def test_readiness_reports_configured_without_revealing_key(self):
        desktop._save_api_key(TEST_KEY)
        with patch.object(desktop, "_api_health", return_value={"online": True, "paper_flags_valid": True}), \
             patch.object(desktop, "_core_status", return_value={}):
            payload = desktop.readiness_payload()
        self.assertTrue(payload["intelligence_configured"])
        self.assertNotIn(TEST_KEY, json.dumps(payload))

    def test_paid_and_unapproved_models_rejected_before_request(self):
        with patch.object(desktop, "_provider_request_detailed") as detailed:
            content, error = desktop._provider_request(
                TEST_KEY, "openai/gpt-4o", "hello", max_tokens=8, timeout=1)
            detailed.assert_not_called()
        self.assertIsNone(content)
        self.assertEqual(error, "no_approved_model")
        self.assertIsNotNone(intelligence._zero_price("0.00001"))

    def test_free_only_pricing_verification(self):
        payload = {"data": [
            {"id": "approved/free", "pricing": {"prompt": "0", "completion": "0"},
             "supported_parameters": ["tools", "structured_outputs"],
             "context_length": 1000, "input_modalities": ["text"]},
            {"id": "approved/paid", "pricing": {"prompt": "0.001", "completion": "0"},
             "supported_parameters": [], "context_length": 1000},
            {"id": "discovered/free", "pricing": {"prompt": "0", "completion": "0"},
             "supported_parameters": ["tools", "tool_choice", "structured_outputs"],
             "context_length": 1000, "input_modalities": ["text"]},
        ]}
        models, discovered, problems = intelligence.parse_catalog(
            payload, frozenset({"approved/free", "approved/paid"}))
        self.assertEqual(list(models), ["approved/free"])
        self.assertEqual([d["id"] for d in discovered], ["discovered/free"])
        self.assertIn("approved/paid", problems)

    def test_connection_test_classifies_failures_without_key_leak(self):
        desktop._save_api_key(TEST_KEY)
        cases = [
            ({"error": "invalid_credential"}, "invalid_credential"),
            ({"error": "provider_outage"}, "all_models_failed"),
            ({"error": "network_failure"}, "all_models_failed"),
        ]
        for response, expected_reason in cases:
            desktop.ORCHESTRATOR = None
            with patch.object(desktop, "_openrouter_models", side_effect=fake_catalog), \
                 patch.object(desktop, "_provider_request_detailed",
                              return_value={"content": None, "error": response["error"],
                                            "usage": {}, "rate_limits": {}}):
                result = desktop.test_provider_connection()
            self.assertFalse(result["ok"])
            self.assertEqual(result["reason"], expected_reason)
            self.assertNotIn(TEST_KEY, json.dumps(result))

    def test_no_credential_and_no_approved_model_are_distinct(self):
        desktop.ORCHESTRATOR = None
        result = desktop.test_provider_connection()
        self.assertEqual(result["reason"], "no_credential")
        desktop._save_api_key(TEST_KEY)
        desktop.ORCHESTRATOR = None
        with patch.object(desktop, "_openrouter_models", return_value={"data": []}):
            result = desktop.test_provider_connection()
        self.assertEqual(result["reason"], "no_approved_model")

    def test_chat_works_without_core_and_never_uses_paid_models(self):
        desktop.ORCHESTRATOR = None
        with patch.object(desktop, "_read_api_key", return_value=(None, "none")), \
             patch.object(desktop, "_core_status_online", return_value=False):
            reply = desktop._chat_reply("hello")
        self.assertIn("Intelligence Configuration", reply)
        self.assertNotIn(TEST_KEY, reply)

    def test_intelligence_has_no_trading_path(self):
        source = (Path(desktop.__file__).parent / "desktop.py").read_text(encoding="utf-8")
        self.assertNotIn("from spectra_alpha2.governor import", source)
        self.assertNotIn("from spectra_alpha2.execution import", source)
        with patch.object(desktop, "run_action") as run_action:
            desktop.test_provider_connection()
            run_action.assert_not_called()


class IntelligenceHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.environ.get("TMPDIR", "/tmp")) / "spectra-intel-http-tests"
        self.tmp.mkdir(parents=True, exist_ok=True)
        self._patches = [
            patch.object(desktop, "INTELLIGENCE_DIR", self.tmp),
            patch.object(desktop, "INTELLIGENCE_CONFIG_FILE", self.tmp / "intelligence.json"),
            patch.object(desktop, "FALLBACK_KEY_FILE", self.tmp / "openrouter.key"),
            patch.object(desktop, "_secret_tool", return_value=None),
            patch.dict(os.environ, {"OPENROUTER_API_KEY": ""}),
        ]
        for item in self._patches:
            item.start()
        desktop.ORCHESTRATOR = None
        (self.tmp / "openrouter.key").unlink(missing_ok=True)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), desktop.DesktopHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        (self.tmp / "openrouter.key").unlink(missing_ok=True)
        desktop.ORCHESTRATOR = None
        for item in reversed(self._patches):
            item.stop()

    def _post(self, path, payload):
        request = Request(self.base + path,
                          data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json", "Origin": self.base},
                          method="POST")
        with urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())

    def test_save_status_remove_round_trip_without_key_in_responses(self):
        status, saved = self._post("/api/intelligence/api-key", {"api_key": TEST_KEY})
        self.assertEqual(status, 200)
        self.assertNotIn(TEST_KEY, json.dumps(saved))
        with urlopen(self.base + "/api/intelligence/config", timeout=5) as response:
            config = json.loads(response.read())
        self.assertTrue(config["configured"])
        self.assertNotIn(TEST_KEY, json.dumps(config))
        status, removed = self._post("/api/intelligence/api-key/remove", {})
        self.assertEqual(status, 200)
        self.assertTrue(removed["ok"])

    def test_cross_origin_credential_write_rejected(self):
        request = Request(self.base + "/api/intelligence/api-key",
                          data=json.dumps({"api_key": TEST_KEY}).encode(),
                          headers={"Content-Type": "application/json",
                                   "Origin": "https://example.invalid"}, method="POST")
        with self.assertRaises(HTTPError) as raised:
            urlopen(request, timeout=5)
        self.assertEqual(raised.exception.code, 403)
        self.assertFalse((self.tmp / "openrouter.key").exists())

    def test_unapproved_model_override_rejected(self):
        with self.assertRaises(HTTPError) as raised:
            self._post("/api/intelligence/model", {"model": "openai/gpt-4o"})
        self.assertEqual(raised.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
