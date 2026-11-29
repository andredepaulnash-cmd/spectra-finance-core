"""First-run registry integration: approval roster is never a stale import snapshot."""
from __future__ import annotations

import os
import time
from unittest.mock import patch

from spectra_alpha2 import desktop, model_catalog

APPROVED = ("google/gemma-4-31b-it:free", "nvidia/nemotron-3.5-lightning:free")


def catalog():
    return {"data": [{
        "id": mid, "name": mid, "context_length": 8192,
        "pricing": {"prompt": "0", "completion": "0"},
        "architecture": {"input_modalities": ["text"]},
        "supported_parameters": ["tools", "tool_choice"],
        "endpoints": [{"id": "e1"}], "top_provider": {"max_completion_tokens": 1024},
    } for mid in APPROVED]}


def test_clean_install_syncs_approved_roster_before_authorization(tmp_path):
    registry_file = tmp_path / "registry.json"
    previous = desktop.FREE_REGISTRY
    desktop.FREE_REGISTRY = None
    desktop.APPROVED_FREE_MODELS = frozenset()  # clean-install import snapshot
    try:
        with patch.dict(os.environ, {"SPECTRA_FREE_MODEL_REGISTRY_FILE": str(registry_file)}), \
             patch.object(model_catalog, "fetch_catalog", return_value=catalog()):
            roster = desktop._approved_free_models()
            assert set(roster) == set(APPROVED)
            for model in APPROVED:
                assert desktop._validate_model(model) is None
            assert desktop._provider_request("unused-key", "vendor/paid", "hi",
                                             max_tokens=8, timeout=1) == (None, "no_approved_model")
            assert registry_file.exists()
    finally:
        desktop.FREE_REGISTRY = previous
        desktop.APPROVED_FREE_MODELS = frozenset(APPROVED)


def test_catalog_failure_preserves_last_known_good_and_roster(tmp_path):
    registry_file = tmp_path / "registry.json"
    previous = desktop.FREE_REGISTRY
    desktop.FREE_REGISTRY = None
    try:
        with patch.dict(os.environ, {"SPECTRA_FREE_MODEL_REGISTRY_FILE": str(registry_file)}):
            with patch.object(model_catalog, "fetch_catalog", return_value=catalog()):
                assert set(desktop._approved_free_models()) == set(APPROVED)
            desktop._free_registry()._state["next_refresh"] = 0
            with patch.object(model_catalog, "fetch_catalog", side_effect=OSError("offline")):
                desktop._free_registry().refresh(force=True, now=time.time())
                roster = desktop._approved_free_models()
                audit = desktop._free_registry().audit()
            assert set(roster) == set(APPROVED)
            assert audit["stale"] is True and audit["refresh_error"] == "OSError"
            assert audit["total_discovered"] == len(APPROVED)
    finally:
        desktop.FREE_REGISTRY = previous
