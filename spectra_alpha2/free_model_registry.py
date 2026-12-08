"""Persistent OpenRouter Free Model Registry for Spectra Intelligence.

Discovery verifies $0 pricing from the live public catalog. Approval is a
separate, explicit Architect state. The registry keeps the last known good
catalog across refresh failures and revalidates pricing before inference.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from . import model_catalog

DEFAULT_REGISTRY_FILE = Path.home() / ".config" / "spectra-alpha2" / "free_model_registry.json"
DEFAULT_APPROVED = (
    "google/gemma-4-31b-it:free",
    "nvidia/nemotron-3.5-lightning:free",
)

_REFRESH_SECONDS_DEFAULT = 24 * 60 * 60


def _env_has_approved() -> frozenset[str]:
    txt = os.environ.get("SPECTRA_APPROVED_FREE_MODELS", "").strip()
    if txt:
        return frozenset(m.strip() for m in txt.split(",") if m.strip())
    return frozenset(DEFAULT_APPROVED)


def _secret_service_has_key(key_name: str = "openrouter-api-key") -> bool:
    import shutil
    tool = shutil.which("secret-tool")
    if not tool:
        return False
    try:
        completed = subprocess.run(
            [tool, "search", "--label", key_name],
            capture_output=True, text=True, timeout=5,
        )
        return completed.returncode == 0 and bool(completed.stdout.strip())
    except Exception:
        return False


def _secret_service_read_key(key_name: str = "openrouter-api-key") -> str | None:
    import subprocess
    import shutil
    tool = shutil.which("secret-tool")
    if not tool:
        return None
    try:
        completed = subprocess.run(
            [tool, "read", "--label", key_name],
            capture_output=True, text=True, timeout=5,
        )
        if completed.returncode == 0 and completed.stdout.strip():
            return completed.stdout.strip()
    except Exception:
        pass
    return None


def _env_has_key() -> str | None:
    val = os.environ.get("OPENROUTER_API_KEY", "").strip()
    return val if val else None


def _load_api_key() -> str | None:
    secret = _secret_service_read_key()
    if secret:
        return secret
    return _env_has_key()


def _save_api_key_to_secret(key: str) -> bool:
    import shutil
    tool = shutil.which("secret-tool")
    if not tool:
        return False
    try:
        completed = subprocess.run(
            [tool, "store", "--label", "openrouter-api-key", "--service", "spectra-finance-alpha2"],
            input=key, capture_output=True, text=True, timeout=10,
        )
        return completed.returncode == 0
    except Exception:
        return False


class FreeModelRegistry:
    """Persistent registry of OpenRouter models with strict $0 verification.

    The registry persists across process restarts. A refresh fetches the live
    catalog from OpenRouter, validates every model's current pricing metadata,
    classifies models into discovery / verification / approval states, and
    preserves historical records when a model disappears from the upstream
    catalog.
    """

    def __init__(self, path: Path | None = None, /,
                 *,
                 catalog_url: str = model_catalog.DEFAULT_OPENROUTER_MODELS_URL,
                 refresh_seconds: int | None = None) -> None:
        self.path = Path(path or os.environ.get("SPECTRA_FREE_MODEL_REGISTRY_FILE", str(DEFAULT_REGISTRY_FILE)))
        self.catalog_url = catalog_url
        if refresh_seconds is None:
            rs = os.environ.get("SPECTRA_FREE_MODEL_REFRESH_SECONDS")
            self.refresh_seconds = int(rs) if rs else _REFRESH_SECONDS_DEFAULT
        else:
            self.refresh_seconds = refresh_seconds
        self.approved_ids: list[str] = list(_env_has_approved())
        self._state: dict = self._load()

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("models"), dict):
                if data.get("version") is None:
                    data["version"] = 1
                return data
        except (OSError, json.JSONDecodeError):
            pass
        approved = [m.strip() for m in str(os.environ.get(
            "SPECTRA_APPROVED_FREE_MODELS", ",".join(DEFAULT_APPROVED))).split(",") if m.strip()]
        return {
            "version": 1, "last_refresh": None, "next_refresh": None,
            "stale": True, "refresh_error": None,
            "models": {}, "approved_ids": approved,
            "changes": [],
        }

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(self._state, handle, indent=2, sort_keys=True)
        os.chmod(self.path, 0o600)

    def refresh(self, *, force: bool = False, now: float | None = None) -> dict:
        now = now or time.time()
        cached_at = self._state.get("last_refresh")
        if not force and cached_at is not None and now - float(cached_at) < self.refresh_seconds:
            grid = (now // self.refresh_seconds) * self.refresh_seconds + self.refresh_seconds
            if grid - float(cached_at) < self.refresh_seconds:
                return {"refreshed": False, "reason": "not_due",
                        "next_refresh": self._state.get("next_refresh")}
        try:
            payload = model_catalog.fetch_catalog(self.catalog_url)
        except Exception as exc:
            self._state.update({
                "stale": True, "refresh_error": type(exc).__name__,
                "next_refresh": None,
            })
            self.save()
            return {"refreshed": False, "reason": "catalog_failure",
                    "error": type(exc).__name__, "stale": True}
        discovered = model_catalog.discover(payload, approved_ids=frozenset(self.approved_ids))
        old = self._state.get("models", {})
        new_models: dict[str, dict] = {}
        changes: list[dict] = []
        for item in discovered["discovered"]:
            prior = old.get(item["id"], {})
            record = {
                **item,
                "last_discovery": now,
                "last_test": prior.get("last_test"),
                "test_results": prior.get("test_results", []),
                "compatibility_score": prior.get("compatibility_score", 0),
                "state": item.get("state", "unavailable"),
                "availability": item.get("availability", "unavailable"),
                "verified_free": item.get("verified_free", False),
                "reasons": item.get("reasons", []),
                "api_backend": "openrouter_catalog",
                "first_discovery": prior.get("first_discovery"),
            }
            if prior.get("first_discovery") is None:
                record["first_discovery"] = prior.get("first_discovery", now)
            new_models[item["id"]] = record
            if item["id"] not in old:
                changes.append({"kind": "added", "id": item["id"]})
            else:
                for field in ("prompt_price", "completion_price", "availability",
                              "context_length", "supports_tools",
                              "supports_structured", "supports_reasoning"):
                    if str(prior.get(field)) != str(item.get(field)):
                        changes.append({"kind": "changed", "id": item["id"],
                                        "field": field,
                                        "before": str(prior.get(field)),
                                        "after": str(item.get(field))})
        for missing_id in sorted(set(old) - set(new_models)):
            old_record = old[missing_id]
            old_record["last_seen"] = now
            old_record["state"] = "removed"
            old_record["availability"] = "unavailable"
            old_record["reasons"] = old_record.get("reasons", []) + ["disappeared_from_catalog"]
            new_models[missing_id] = old_record
            changes.append({"kind": "removed", "id": missing_id})
        for model_id, record in new_models.items():
            rejected = not record.get("verified_free")
            compatible = (record.get("verified_free")
                          and record.get("chat_compatible")
                          and record.get("availability") == "available")
            tested = bool(record.get("last_test"))
            approved = (record.get("approved")
                        and record.get("verified_free")
                        and record.get("chat_compatible")
                        and record.get("availability") == "available")
            state = ("rejected" if rejected
                     else "approved" if approved
                     else "tested" if tested
                     else "compatible" if compatible
                     else "unavailable")
            record["state"] = state
            record["previous_state"] = old.get(model_id, {}).get("state")
        self._state.update({
            "models": new_models,
            "last_refresh": now,
            "next_refresh": now + self.refresh_seconds,
            "stale": False,
            "refresh_error": None,
            "changes": changes[-200:],
            "api_backend": "openrouter_catalog",
        })
        self.save()
        return {"refreshed": True, "count": len(new_models),
                "changes": len(changes),
                "next_refresh": self._state["next_refresh"]}

    def approve(self, model_id: str, /, *, by_architect: bool = True) -> dict:
        record = self._state["models"].get(model_id)
        if record is None:
            raise ValueError("unknown model")
        if not record.get("verified_free"):
            raise ValueError("only a verified-free discovered model can be approved")
        if model_id not in self.approved_ids:
            self.approved_ids.append(model_id)
        record["approved"] = True
        record["state"] = "approved"
        record["approved_by"] = "architect" if by_architect else "system"
        record["approved_at"] = time.time()
        self.save()
        return {"approved": True, "id": model_id, "approved_by": record["approved_by"]}

    def reject(self, model_id: str, reason: str = "Architect rejection", /) -> dict:
        self.approved_ids = [m for m in self.approved_ids if m != model_id]
        record = self._state["models"].get(model_id)
        if record is not None:
            record["approved"] = False
            record["state"] = "rejected"
            record["rejection_reason"] = reason[:300]
            record["rejected_at"] = time.time()
        self.save()
        return {"approved": False, "id": model_id, "reason": reason[:300]}

    def record_test(self, model_id: str, results: list[dict], score: int, /,
                    *, now: float | None = None) -> None:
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
        """Return a tuple of approved model IDs (strings)."""
        approved = []
        for model_id in self.approved_ids:
            record = self._state["models"].get(model_id)
            if record is None:
                continue
            if not record.get("verified_free"):
                continue
            if record.get("availability") != "available":
                continue
            approved.append(model_id)
        return tuple(approved)

    def catalog_payload(self) -> dict:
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
            "approved": len(self.approved_ids),
            "available": len([m for m in models if m.get("availability") == "available"]),
            "unavailable": len([m for m in models if m.get("availability") != "available"]),
            "rejected": len([m for m in models if m["state"] == "rejected"]),
            "approved_ids": list(self.approved_ids),
            "models": models,
            "changes": self._state.get("changes", []),
            "api_backend": self._state.get("api_backend"),
        }

    def refresh_now(self, /, *, force: bool = False) -> dict:
        return self.refresh(force=force)

    @staticmethod
    def grid_align(now: float | None = None) -> float:
        n = now or time.time()
        return ((n // _REFRESH_SECONDS_DEFAULT) * _REFRESH_SECONDS_DEFAULT) + _REFRESH_SECONDS_DEFAULT

    @staticmethod
    def seconds_until_next(cached_at: float | None = None) -> float:
        n = time.time() if cached_at is None else cached_at
        grid = ((n // _REFRESH_SECONDS_DEFAULT) * _REFRESH_SECONDS_DEFAULT) + _REFRESH_SECONDS_DEFAULT
        return max(0.0, grid - time.time())


def make_registry(path: Path | None = None) -> FreeModelRegistry:
    """Factory so the existing callers (desktop.py, intelligence.py) keep working."""
    return FreeModelRegistry(path)
