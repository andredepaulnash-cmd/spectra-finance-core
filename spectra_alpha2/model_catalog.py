"""Read-only OpenRouter catalog discovery and strict $0 verification.

Discovery and verification never constitute Architect approval, never send
inference requests, and never infer price from a model name or suffix.
"""
from __future__ import annotations

import json
import time
import urllib.request
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

DEFAULT_OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"


@dataclass(frozen=True, slots=True)
class DiscoveredModel:
    id: str
    name: str
    prompt_price: str | None
    completion_price: str | None
    context_length: int
    max_output: int
    modalities: tuple[str, ...]
    chat_compatible: bool
    supports_tools: bool
    supports_structured: bool
    supports_reasoning: bool
    availability: str
    verified_free: bool
    is_free_router: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "id": self.id, "name": self.name,
            "prompt_price": self.prompt_price, "completion_price": self.completion_price,
            "context_length": self.context_length, "max_output": self.max_output,
            "modalities": list(self.modalities), "chat_compatible": self.chat_compatible,
            "supports_tools": self.supports_tools,
            "supports_structured": self.supports_structured,
            "supports_reasoning": self.supports_reasoning,
            "availability": self.availability, "verified_free": self.verified_free,
            "is_free_router": self.is_free_router, "reasons": list(self.reasons),
        }


def _price(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return amount if amount.is_finite() else None


def fetch_catalog(url: str = DEFAULT_OPENROUTER_MODELS_URL, *, timeout: float = 15) -> dict:
    """Public model catalog only; no credentials and no inference requests."""
    request = urllib.request.Request(url)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("OpenRouter catalog response is not a model list")
    return payload


def classify_item(item: dict) -> DiscoveredModel:
    """Classify a single catalog model into verification/availability state.

    A model qualifies as FREE only when both prompt_price and completion_price
    are exactly zero. Any other value (missing, ambiguous, nonzero, etc.) makes
    it NOT free. If pricing cannot be verified, mark UNVERIFIED not FREE.
    """
    model_id = str(item.get("id") or "")
    pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
    prompt_raw = pricing.get("prompt")
    completion_raw = pricing.get("completion")
    prompt = _price(prompt_raw)
    completion = _price(completion_raw)
    params = set(item.get("supported_parameters") or [])
    architecture = item.get("architecture") if isinstance(item.get("architecture"), dict) else {}
    modalities = tuple(str(m).lower() for m in (architecture.get("input_modalities") or []))
    chat = "text" in modalities or bool(architecture.get("output_modalities"))
    endpoints = item.get("endpoints") or []
    expiration = item.get("expiration_date")
    reasons: list[str] = []
    if prompt is None or completion is None:
        reasons.append("pricing_missing_or_unverifiable")
    else:
        if prompt != 0:
            reasons.append("nonzero_input_price")
        if completion != 0:
            reasons.append("nonzero_output_price")
    if not model_id:
        reasons.append("missing_model_id")
    if not chat:
        reasons.append("not_chat_compatible")
    if not endpoints:
        reasons.append("no_available_endpoints")
    if expiration:
        try:
            if float(expiration) <= time.time():
                reasons.append("expired")
        except (TypeError, ValueError):
            reasons.append("unverifiable_expiration")
    verified = not reasons
    return DiscoveredModel(
        id=model_id, name=str(item.get("name") or model_id),
        prompt_price=str(prompt_raw) if prompt_raw is not None else None,
        completion_price=str(completion_raw) if completion_raw is not None else None,
        context_length=int(item.get("context_length") or 0),
        max_output=int((item.get("top_provider") or {}).get("max_completion_tokens") or 0),
        modalities=modalities, chat_compatible=chat,
        supports_tools="tools" in params and "tool_choice" in params,
        supports_structured="structured_outputs" in params or "response_format" in params,
        supports_reasoning="reasoning" in params,
        availability="available" if "no_available_endpoints" not in reasons else "unavailable",
        verified_free=verified, is_free_router=model_id == "openrouter/free",
        reasons=tuple(reasons),
    )


def discover(payload: dict, *, approved_ids: frozenset[str] | None = None) -> dict:
    """Classify every catalog model into discovery / verification / approval states.

    Returns a dict with classified models in multiple categories. Discovery and
    $0 verification do not constitute Architect approval. No inference request
    is sent to an unapproved candidate.
    """
    approved_ids = approved_ids or frozenset()
    models = [classify_item(item) for item in (payload or {}).get("data", [])
              if isinstance(item, dict)]
    verified = [m for m in models if m.verified_free]
    compatible = [m for m in verified if m.chat_compatible and m.availability == "available"]
    tool_capable = [m for m in compatible if m.supports_tools]
    structured_capable = [m for m in compatible if m.supports_structured]
    approved = [m for m in models if m.id in approved_ids]
    approved_executable = [m for m in approved
                           if m.verified_free and m.chat_compatible and m.availability == "available"]
    rejected = [m for m in models if not m.verified_free]
    missing_approved = sorted(approved_ids - {m.id for m in models})
    unverified_approved = sorted(m.id for m in approved if not m.verified_free)
    return {
        "discovered": [m.to_dict() for m in models],
        "verified_free": [m.to_dict() for m in verified],
        "compatible_available": [m.to_dict() for m in compatible],
        "tool_capable": [m.to_dict() for m in tool_capable],
        "structured_capable": [m.to_dict() for m in structured_capable],
        "approved": [m.to_dict() for m in approved],
        "approved_executable": [m.to_dict() for m in approved_executable],
        "rejected": [m.to_dict() for m in rejected],
        "missing_approved_ids": missing_approved,
        "unverified_approved_ids": unverified_approved,
        "free_router": next((m.to_dict() for m in models if m.is_free_router), None),
        "approval_note": "Discovery and $0 verification do not constitute Architect approval. "
                         "No inference request is sent to an unapproved candidate.",
        "free_router_note": "openrouter/free advertises $0 and tool/structured support but is a "
                            "dynamic router; Spectra does not auto-enable it because the exact "
                            "model selected per request cannot be verified in advance.",
    }


# ── Refresh scheduler helpers ──────────────────────────────────────────────

REFRESH_SECONDS = 6 * 60 * 60  # 6 hours default

REFRESH_KEY = "spectra_free_model_refresh"


def refresh_should_run(cached_at: float | None, *, force: bool = False) -> bool:
    """Return True if a refresh should run now.

    - If force: always run.
    - If cached_at is None (no catalog ever fetched): run.
    - If cached_at is stale (older than REFRESH_SECONDS): run.
    - Otherwise: don't run.
    """
    if force:
        return True
    if cached_at is None:
        return True
    return time.time() - cached_at >= REFRESH_SECONDS


def next_refresh_at(cached_at: float | None) -> float | None:
    """Compute the next time a refresh should be attempted.

    If cached_at is None, return REFRESH_SECONDS from now.
    Otherwise return the earliest time >= now that is a multiple of
    REFRESH_SECONDS after cached_at (so the schedule stays aligned).
    """
    now = time.time()
    if cached_at is None:
        return now + REFRESH_SECONDS
    # Align to the 6-hour grid after cached_at
    grid = ((now - cached_at) // REFRESH_SECONDS) * REFRESH_SECONDS + cached_at
    if grid <= now:
        grid += REFRESH_SECONDS
    return grid


def refresh_on_startup(cached_at: float | None, *, force: bool = False) -> bool:
    """Convenient check for 'should we refresh when the app starts'."""
    return refresh_should_run(cached_at, force=force)


# ── Secret Service integration ────────────────────────────────────────────

def _secret_service_has_key(key_name: str) -> bool:
    """Check if OS Secret Service stores *key_name*.

    Returns True only when the secret-tool CLI is available and the secret
    exists; never falls back to environment variables (those are handled
    separately by the caller if desired).
    """
    import shutil
    tool = shutil.which("secret-tool")
    if not tool:
        return False
    try:
        # Look for a generic secret item; most distros use a descriptive label.
        completed = subprocess.run(
            [tool, "search", "--label", key_name],
            capture_output=True, text=True, timeout=5,
        )
        return completed.returncode == 0 and bool(completed.stdout.strip())
    except Exception:
        return False


def _secret_service_read_key(key_name: str) -> str | None:
    """Read the OpenRouter API key from OS Secret Service.

    Returns the secret string if found, or None if the secret does not exist
    or the CLI is unavailable. Never returns the key as environment variable
    to avoid leaking it into process listings.
    """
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


# ── Provider request with bounded timeout ──────────────────────────────────

def _provider_request_detailed(api_key: str, model_id: str, messages: list[dict],
                               *, max_tokens: int = 64, timeout: float = 30) -> dict:
    """Send one bounded inference request to OpenRouter chat completions.

    Returns the parsed JSON response dict, or raises a model_tester.ModelTestError.
    """
    from . import model_tester
    body = {
        "model": model_id,
        "messages": messages,
        "max_tokens": max_tokens,
    }
    request = urllib.request.Request(
        model_tester.OPENROUTER_CHAT_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "HTTP-Referer": "https://spectra-finance.local",
            "X-Title": "Spectra Finance Alpha 2.0",
        },
        method="POST",
    )
    started = time.monotonic()
    with urllib.request.urlopen(request, timeout=timeout) as response:
        result = json.loads(response.read().decode("utf-8"))
    latency = time.monotonic() - started
    returned = str(result.get("model") or "")
    if returned and returned != model_id:
        raise model_tester.ModelTestError("provider returned a different model than authorized")
    usage = result.get("usage") or {}
    cost = usage.get("cost")
    if cost is not None:
        try:
            if Decimal(str(cost)) > 0:
                raise model_tester.ModelTestError("provider reported a nonzero cost for the test request")
        except (ValueError, ArithmeticError):
            raise model_tester.ModelTestError("provider cost evidence is invalid")
    choices = result.get("choices") or []
    message = choices[0].get("message", {}) if choices else {}
    content = str(message.get("content") or "")
    tool_calls = message.get("tool_calls") or []
    return {
        "task": "basic",
        "model": model_id,
        "returned_model": returned or model_id,
        "max_tokens": max_tokens,
        "latency_seconds": round(latency, 3),
        "usage": usage,
        "cost_reported": cost,
        "content_length": len(content),
        "tool_calls_demonstrated": len(tool_calls),
        "ok": True,
    }
