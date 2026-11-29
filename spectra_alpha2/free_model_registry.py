"""Persistent OpenRouter Free Model Registry for Spectra Intelligence.

Discovery verifies $0 pricing from the live public catalog. Approval is a
separate, explicit Architect state. The registry keeps the last known good
catalog across refresh failures and revalidates pricing before inference.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from . import model_catalog

DEFAULT_REGISTRY_FILE = Path.home() / ".config" / "spectra-alpha2" / "free_model_registry.json"
DEFAULT_APPROVED = (
    "google/gemma-4-31b-it:free",
    "nvidia/nemotron-3.5-lightning:free",
)
REFRESH_SECONDS = 24 * 60 * 60
STATE_ORDER = ("discovered", "compatible", "tested", "approved", "unavailable", "rejected")


class FreeModelRegistry:
    def __init__(self, path: Path | None = None, *, catalog_url: str = model_catalog.DEFAULT_OPENROUTER_MODELS_URL):
        self.path = Path(path or os.environ.get("SPECTRA_FREE_MODEL_REGISTRY_FILE", DEFAULT_REGISTRY_FILE))
        self.catalog_url = catalog_url
        self._state: dict = self._load()

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("models"), dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
        approved = [m.strip() for m in str(os.environ.get(
            "SPECTRA_APPROVED_FREE_MODELS", ",".join(DEFAULT_APPROVED))).split(",") if m.strip()]
        return {
            "version": 1, "last_refresh": None, "next_refresh": None, "stale": True,
            "refresh_error": None, "models": {}, "approved_ids": approved,
            "changes": [],
        }

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(self._state, handle, indent=2, sort_keys=True)
        os.chmod(self.path, 0o600)

    @staticmethod
    def _record(model: dict, *, approved_ids: list[str]) -> dict:
        rejected = not model["verified_free"]
        compatible = model["verified_free"] and model["chat_compatible"] and model["availability"] == "available"
        tested = bool(model.get("last_test"))
        approved = model["id"] in approved_ids and compatible
        state = "rejected" if rejected else (
            "approved" if approved else "tested" if tested else "compatible" if compatible else "unavailable")
        previous = model.get("state")
        return {
            **model,
            "state": state, "previous_state": previous,
            "compatibility_score": model.get("compatibility_score", 0),
            "test_results": model.get("test_results", []),
            "approved": approved,
        }

    def refresh(self, *, now: float | None = None, force: bool = False) -> dict:
        now = now or time.time()
        next_refresh = self._state.get("next_refresh")
        if not force and next_refresh and now < float(next_refresh) and self._state.get("models"):
            return {"refreshed": False, "reason": "not_due", "next_refresh": next_refresh}
        try:
            payload = model_catalog.fetch_catalog(self.catalog_url)
        except Exception as exc:
            self._state["stale"] = True
            self._state["refresh_error"] = type(exc).__name__
            self._state["next_refresh"] = now + 3600  # retry sooner, not continuously
            self.save()
            return {"refreshed": False, "reason": "catalog_failure", "error": type(exc).__name__,
                    "stale": True}
        discovered = model_catalog.discover(payload, approved_ids=frozenset(self._state["approved_ids"]))
        old = self._state.get("models", {})
        new_models: dict[str, dict] = {}
        changes: list[dict] = []
        for item in discovered["discovered"]:
            prior = old.get(item["id"], {})
            record = self._record({**item,
                "last_discovery": now,
                "last_test": prior.get("last_test"),
                "test_results": prior.get("test_results", []),
                "compatibility_score": prior.get("compatibility_score", 0),
            }, approved_ids=self._state["approved_ids"])
            new_models[item["id"]] = record
            if item["id"] not in old:
                changes.append({"kind": "added", "id": item["id"]})
            else:
                for field in ("prompt_price", "completion_price", "availability", "context_length",
                              "supports_tools", "supports_structured"):
                    if prior.get(field) != item.get(field):
                        changes.append({"kind": "changed", "id": item["id"], "field": field,
                                        "before": prior.get(field), "after": item.get(field)})
        for missing in sorted(set(old) - set(new_models)):
            changes.append({"kind": "removed", "id": missing})
        self._state.update({
            "models": new_models, "last_refresh": now, "next_refresh": now + REFRESH_SECONDS,
            "stale": False, "refresh_error": None, "changes": changes[-200:],
        })
        self.save()
        return {"refreshed": True, "count": len(new_models), "changes": len(changes)}

    def approve(self, model_id: str) -> dict:
        record = self._state["models"].get(model_id)
        if record is None or not record.get("verified_free"):
            raise ValueError("only a verified-free discovered model can be approved")
        if model_id not in self._state["approved_ids"]:
            self._state["approved_ids"].append(model_id)
        record["approved"] = True
        record["state"] = "approved"
        self.save()
        return {"approved": True, "id": model_id}

    def reject(self, model_id: str, reason: str = "Architect rejection") -> dict:
        record = self._state["models"].get(model_id)
        if record is None:
            raise ValueError("unknown model")
        self._state["approved_ids"] = [m for m in self._state["approved_ids"] if m != model_id]
        record["approved"] = False
        record["state"] = "rejected"
        record["rejection_reason"] = reason[:300]
        self.save()
        return {"approved": False, "id": model_id, "reason": reason[:300]}

    def record_test(self, model_id: str, results: list[dict], score: int, *, now: float | None = None) -> None:
        record = self._state["models"].get(model_id)
        if record is None:
            raise ValueError("unknown model")
        record["test_results"] = results[-50:]
        record["compatibility_score"] = int(score)
        record["last_test"] = now or time.time()
        if not record.get("approved") and record["state"] in {"compatible", "tested"}:
            record["state"] = "tested"
        self.save()

    def approved_models(self) -> tuple[str, ...]:
        return tuple(m for m in self._state["approved_ids"]
                     if (r := self._state["models"].get(m)) and r.get("approved")
                     and r.get("verified_free") and r.get("availability") == "available")

    def catalog_payload(self) -> dict:
        """Last known good catalog in the shape expected by intelligence.parse_catalog."""
        return {"data": [record for record in self._state["models"].values()]}

    def audit(self) -> dict:
        models = list(self._state["models"].values())
        return {
            "last_refresh": self._state.get("last_refresh"),
            "next_refresh": self._state.get("next_refresh"),
            "stale": bool(self._state.get("stale")),
            "refresh_error": self._state.get("refresh_error"),
            "total_discovered": len(models),
            "compatible": len([m for m in models if m["state"] in {"compatible", "tested", "approved"}]),
            "tested": len([m for m in models if m.get("last_test")]),
            "approved": len(self._state["approved_ids"]),
            "available": len([m for m in models if m.get("availability") == "available"]),
            "unavailable": len([m for m in models if m.get("availability") != "available"]),
            "rejected": len([m for m in models if m["state"] == "rejected"]),
            "approved_ids": list(self._state["approved_ids"]),
            "models": models,
            "changes": self._state.get("changes", []),
        }
