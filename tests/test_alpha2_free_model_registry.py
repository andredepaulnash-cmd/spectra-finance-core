"""Free Model Registry: persistence, refresh, states, strict $0 enforcement."""
from __future__ import annotations

import io
import json
from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import patch

import pytest

from spectra_alpha2 import model_catalog, model_tester
from spectra_alpha2.free_model_registry import FreeModelRegistry


def item(mid, prompt="0", completion="0", *, tools=True):
    params = ["tools", "tool_choice", "structured_outputs", "response_format"] if tools else ["temperature"]
    return {"id": mid, "name": mid, "context_length": 65536,
            "pricing": {"prompt": prompt, "completion": completion},
            "architecture": {"input_modalities": ["text"]},
            "supported_parameters": params, "endpoints": [{"id": "e1"}],
            "top_provider": {"max_completion_tokens": 4096}}


def catalog(*items):
    return {"data": list(items)}


def test_refresh_persists_registry_and_initial_approvals(tmp_path):
    reg = FreeModelRegistry(tmp_path / "registry.json")
    with patch.object(model_catalog, "fetch_catalog", return_value=catalog(
            item("google/gemma-4-31b-it:free"), item("vendor/paid", "0.001", "0.001"))):
        result = reg.refresh(now=1000)
    assert result["refreshed"] is True
    audit = reg.audit()
    assert audit["total_discovered"] == 2
    assert audit["approved"] == 2  # Architect-configured initial candidates
    assert audit["rejected"] == 1
    assert reg.approved_models() == ("google/gemma-4-31b-it:free",)
    reread = FreeModelRegistry(tmp_path / "registry.json")
    assert reread.audit()["last_refresh"] == 1000


def test_refresh_failure_preserves_last_known_good_catalog(tmp_path):
    reg = FreeModelRegistry(tmp_path / "registry.json")
    with patch.object(model_catalog, "fetch_catalog", return_value=catalog(item("a/free"))):
        reg.refresh(now=1000)
    with patch.object(model_catalog, "fetch_catalog", side_effect=OSError("offline")):
        result = reg.refresh(now=2000, force=True)
    assert result["refreshed"] is False and result["stale"] is True
    audit = reg.audit()
    assert audit["stale"] is True and audit["refresh_error"] == "OSError"
    assert audit["total_discovered"] == 1
    assert [m["id"] for m in audit["models"]] == ["a/free"]


def test_schedule_avoids_repeated_catalog_requests(tmp_path):
    reg = FreeModelRegistry(tmp_path / "registry.json")
    with patch.object(model_catalog, "fetch_catalog", return_value=catalog(item("a/free"))) as fetch:
        reg.refresh(now=1000)
        again = reg.refresh(now=2000)
    assert again["refreshed"] is False
    assert fetch.call_count == 1
    assert reg.audit()["next_refresh"] == 1000 + 24 * 60 * 60


def test_approve_reject_and_test_results_are_explicit(tmp_path):
    reg = FreeModelRegistry(tmp_path / "registry.json")
    with patch.object(model_catalog, "fetch_catalog", return_value=catalog(item("a/free"))):
        reg.refresh(now=1000)
    assert reg.approve("a/free")["approved"] is True
    reg.record_test("a/free", [{"task": "basic", "ok": True}], 100, now=1001)
    audit = reg.audit()
    assert audit["tested"] == 1 and audit["approved"] == 3
    assert reg.reject("a/free", "test failure")["approved"] is False
    assert "a/free" not in reg.approved_models()


def test_pre_request_zero_cost_revalidation_rejects_changed_pricing():
    good = catalog(item("a/free"))
    changed = catalog(item("a/free", "0.001", "0"))
    with patch.object(model_catalog, "fetch_catalog", return_value=good):
        assert model_tester.verify_zero_cost("a/free")["id"] == "a/free"
    with patch.object(model_catalog, "fetch_catalog", return_value=changed):
        with pytest.raises(model_tester.ModelTestError, match="pricing no longer verifies"):
            model_tester.verify_zero_cost("a/free")


def test_test_rejects_different_returned_model_and_nonzero_cost():
    @contextmanager
    def response(body):
        yield io.BytesIO(json.dumps(body).encode())

    good = catalog(item("a/free"))
    with patch.object(model_catalog, "fetch_catalog", return_value=good):
        with patch("urllib.request.urlopen", return_value=response({"model": "b/paid", "choices": []})):
            with pytest.raises(model_tester.ModelTestError, match="different model"):
                model_tester.run_test("a/free", "test-key-not-real")
        with patch("urllib.request.urlopen", return_value=response({"model": "a/free", "choices": [],
                                                                    "usage": {"cost": 0.5}})):
            with pytest.raises(model_tester.ModelTestError, match="nonzero cost"):
                model_tester.run_test("a/free", "test-key-not-real")


def test_no_paid_model_can_enter_approved_roster(tmp_path):
    reg = FreeModelRegistry(tmp_path / "registry.json")
    with patch.object(model_catalog, "fetch_catalog", return_value=catalog(item("vendor/paid", "1", "2"))):
        reg.refresh(now=1000)
    with pytest.raises(ValueError):
        reg.approve("vendor/paid")
    assert "vendor/paid" not in reg.approved_models()
    assert reg.audit()["rejected"] == 1
