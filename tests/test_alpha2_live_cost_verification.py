"""Strict per-request $0 enforcement on the real Intelligence routing path."""
from __future__ import annotations

import io
import json
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from spectra_alpha2 import desktop, intelligence, model_catalog, model_tester

APPROVED = frozenset({"a/free"})


class _Headers:
    def get(self, key, default=None):
        return default


class _Response(io.BytesIO):
    headers = _Headers()


@contextmanager
def response(body: dict):
    yield _Response(json.dumps(body).encode("utf-8"))


_ORIGINAL_APPROVED = desktop._approved_free_models


def setup_module(module):
    # Authorization now consults the live registry, not the import-time snapshot.
    desktop._approved_free_models = lambda: APPROVED


def teardown_module(module):
    desktop._approved_free_models = _ORIGINAL_APPROVED


def _catalog():
    return {"data": [{"id": "a/free", "name": "a/free", "context_length": 8192,
                      "pricing": {"prompt": "0", "completion": "0"},
                      "architecture": {"input_modalities": ["text"]},
                      "supported_parameters": ["tools", "tool_choice"],
                      "endpoints": [{"id": "e1"}],
                      "top_provider": {"max_completion_tokens": 1024}}]}


def test_pre_request_recheck_blocks_request_when_pricing_changed():
    opened = []

    def urlopen(*args, **kwargs):
        opened.append(args)
        return response({"model": "a/free", "choices": [{"message": {"content": "x"}}]})

    with patch.object(model_catalog, "fetch_catalog", return_value={
            "data": [dict(_catalog()["data"][0], pricing={"prompt": "0.01", "completion": "0"})]}):
        with patch("urllib.request.urlopen", side_effect=urlopen):
            result = desktop._provider_request_detailed(
                "test-key-not-real", "a/free", [{"role": "user", "content": "hi"}],
                max_tokens=16, timeout=5)
    assert result["error"] == "cost_verification_failed"
    assert opened == []


def test_post_response_rejects_model_substitution_and_nonzero_cost():
    with patch.object(model_catalog, "fetch_catalog", return_value=_catalog()):
        with patch("urllib.request.urlopen", return_value=response(
                {"model": "b/paid", "choices": [{"message": {"content": "x"}}]})):
            result = desktop._provider_request_detailed(
                "test-key-not-real", "a/free", [{"role": "user", "content": "hi"}],
                max_tokens=16, timeout=5)
        assert result["error"] == "model_substitution"

        with patch("urllib.request.urlopen", return_value=response(
                {"model": "a/free", "usage": {"cost": 0.25},
                 "choices": [{"message": {"content": "x"}}]})):
            result = desktop._provider_request_detailed(
                "test-key-not-real", "a/free", [{"role": "user", "content": "hi"}],
                max_tokens=16, timeout=5)
        assert result["error"] == "paid_requirement"


def test_run_test_records_demonstrated_capability_not_advertised_capability():
    body = {"model": "a/free", "usage": {"cost": 0},
            "choices": [{"message": {"content": "{\"ok\": true}",
                                     "tool_calls": [{"id": "c1"}]}}]}
    with patch.object(model_catalog, "fetch_catalog", return_value=_catalog()):
        with patch("urllib.request.urlopen", return_value=response(body)):
            result = model_tester.run_test("a/free", "test-key-not-real", task="tools", max_tokens=256)
    assert result["max_tokens"] == 256
    assert result["tool_calls_demonstrated"] == 1
    assert result["json_valid"] is True
    assert result["returned_model"] == "a/free"
    assert result["cost_reported"] == 0


def test_failover_uses_only_other_approved_model_and_both_fail_is_unavailable(tmp_path):
    calls = []

    def request_fn(api_key, model, messages, *, max_tokens, timeout):
        calls.append(model)
        if model == "a/free":
            return {"content": None, "error": "provider_outage", "usage": {}}
        return {"content": None, "error": "invalid_credential", "usage": {}}

    orch = intelligence.IntelligenceOrchestrator(
        approved_models=APPROVED, metadata_loader=lambda: _catalog(),
        request_fn=request_fn, metrics_path=tmp_path / "metrics.json")
    result = orch.respond("test-key-not-real", "hello")
    assert result["ok"] is False
    assert set(calls).issubset(APPROVED)
    assert all(c in APPROVED for c in result["trace"]["attempts"] and
               [a["model"] for a in result["trace"]["attempts"]])

    orch2 = intelligence.IntelligenceOrchestrator(
        approved_models=APPROVED, metadata_loader=lambda: _catalog(),
        request_fn=lambda *a, **k: {"content": None, "error": "provider_outage", "usage": {}},
        metrics_path=tmp_path / "metrics2.json")
    result2 = orch2.respond("test-key-not-real", "hello")
    # Outage is non-retryable under the taxonomy; no paid model is selected.
    assert result2["ok"] is False
    assert all(a["model"] in APPROVED for a in result2["trace"]["attempts"])
