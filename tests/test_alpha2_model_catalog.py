"""OpenRouter catalog discovery and strict $0 verification."""
from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest

from spectra_alpha2 import intelligence
from spectra_alpha2.model_catalog import classify_item, discover, fetch_catalog

APPROVED = frozenset({"meta-llama/llama-3.1-8b-instruct:free"})


def item(mid="vendor/model:free", prompt="0", completion="0", *, endpoints=1, params=None,
         modalities=("text",), expiration=None):
    return {
        "id": mid, "name": mid, "context_length": 32768,
        "pricing": {"prompt": prompt, "completion": completion},
        "architecture": {"input_modalities": list(modalities)},
        "supported_parameters": params if params is not None else ["tools", "tool_choice", "structured_outputs"],
        "endpoints": [{"id": "e%d" % i} for i in range(endpoints)],
        "expiration_date": expiration,
        "top_provider": {"max_completion_tokens": 4096},
    }


def test_free_model_is_verified_from_pricing_not_name():
    m = classify_item(item())
    assert m.verified_free is True and m.reasons == ()
    m2 = classify_item(item(mid="vendor/model:free", prompt="0.001"))
    assert m2.verified_free is False and "nonzero_input_price" in m2.reasons


def test_missing_and_changed_pricing_are_rejected():
    assert "pricing_missing_or_unverifiable" in classify_item(item(completion=None)).reasons
    assert "nonzero_output_price" in classify_item(item(completion="0.0005")).reasons
    assert classify_item(item(prompt="not-a-number")).verified_free is False


def test_unavailable_and_expired_models_are_rejected():
    assert "no_available_endpoints" in classify_item(item(endpoints=0)).reasons
    assert "expired" in classify_item(item(expiration=1)).reasons


def test_tool_and_structured_capability_recorded():
    m = classify_item(item(params=["temperature"]))
    assert m.verified_free is True
    assert m.supports_tools is False and m.supports_structured is False
    d = discover({"data": [item()]})
    assert d["tool_capable"] and d["structured_capable"]


def test_free_router_metadata_is_reported_not_auto_enabled():
    m = classify_item(item(mid="openrouter/free"))
    assert m.is_free_router is True and m.verified_free is True
    d = discover({"data": [item(mid="openrouter/free")]})
    assert d["free_router"]["id"] == "openrouter/free"
    assert "does not auto-enable" in d["free_router_note"]
    assert "do not constitute Architect approval" in d["approval_note"]


def test_stale_approved_ids_and_unverified_approved_are_explicit():
    d = discover({"data": [item(mid="other/model:free")]}, approved_ids=APPROVED)
    assert APPROVED.issubset(set(d["missing_approved_ids"]))
    assert d["approved_executable"] == []
    d2 = discover({"data": [item(mid="meta-llama/llama-3.1-8b-instruct:free", prompt="0.002")]},
                  approved_ids=APPROVED)
    assert d2["unverified_approved_ids"] == sorted(APPROVED)


def test_provider_error_enables_fail_closed_no_paid_fallback(tmp_path):
    calls = []

    def request_fn(*args, **kwargs):
        calls.append(args)
        raise AssertionError("no inference request may be sent without approved models")

    orch = intelligence.IntelligenceOrchestrator(
        approved_models=APPROVED, metadata_loader=lambda: (_ for _ in ()).throw(OSError("catalog down")),
        request_fn=request_fn, metrics_path=tmp_path / "metrics.json")
    result = orch.respond("test-key", "hello")
    assert result["ok"] is False
    assert result["trace"]["outcome"] == "no_approved_model"
    assert calls == []


def test_no_credential_exposure_in_discovery_payload():
    d = discover({"data": [item()]})
    blob = str(d)
    for token in ("sk-or-v1", "Bearer", "Authorization"):
        assert token not in blob
