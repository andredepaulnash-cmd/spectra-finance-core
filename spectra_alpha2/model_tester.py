"""Controlled OpenRouter model tests with strict pre-request $0 revalidation."""
from __future__ import annotations

import json
import time
import urllib.request
from decimal import Decimal
from typing import Any, Callable

from . import model_catalog

OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"


class ModelTestError(RuntimeError):
    pass


def verify_zero_cost(model_id: str, *, catalog_url: str = model_catalog.DEFAULT_OPENROUTER_MODELS_URL) -> dict:
    """Immediately revalidate the exact model ID and pricing before inference."""
    payload = model_catalog.fetch_catalog(catalog_url)
    match = next((item for item in payload.get("data", [])
                  if isinstance(item, dict) and str(item.get("id")) == model_id), None)
    if match is None:
        raise ModelTestError("model is no longer present in the live catalog")
    record = model_catalog.classify_item(match)
    if not record.verified_free:
        raise ModelTestError("pricing no longer verifies as $0: " + ", ".join(record.reasons))
    return match


def run_test(model_id: str, api_key: str, *, task: str = "basic",
             urlopen: Callable | None = None,
             catalog_url: str = model_catalog.DEFAULT_OPENROUTER_MODELS_URL,
             timeout: float = 20) -> dict:
    """Run one bounded, non-trading inference test for an exact verified-free model."""
    spec = verify_zero_cost(model_id, catalog_url=catalog_url)
    prompts = {
        "basic": "Reply with the single word: ready",
        "reasoning": "Explain in two sentences why a fee-adjusted exit target differs from gross price appreciation.",
        "structured": "Return JSON only: {\"ok\": true}",
        "tools": "Summarize the available tool contract in one sentence.",
    }
    body: dict[str, Any] = {
        "model": model_id,
        "messages": [{"role": "user", "content": prompts.get(task, prompts["basic"])}],
        "max_tokens": 64,
    }
    if task == "structured":
        body["response_format"] = {"type": "json_object"}
    if task == "tools":
        body["tools"] = [{"type": "function", "function": {
            "name": "echo", "description": "Echo a value", "parameters": {
                "type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}}}]
    request = urllib.request.Request(
        OPENROUTER_CHAT_URL, data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json",
                 "HTTP-Referer": "https://spectra-finance.local", "X-Title": "Spectra Finance Alpha 2.0"},
        method="POST")
    opener = urlopen or urllib.request.urlopen
    started = time.monotonic()
    with opener(request, timeout=timeout) as response:
        result = json.loads(response.read().decode("utf-8"))
    latency = time.monotonic() - started
    returned = str(result.get("model") or "")
    if returned and returned != model_id:
        raise ModelTestError("provider returned a different model than authorized")
    usage = result.get("usage") or {}
    cost = usage.get("cost")
    if cost is not None:
        try:
            if Decimal(str(cost)) > 0:
                raise ModelTestError("provider reported a nonzero cost for the test request")
        except (ValueError, ArithmeticError):
            raise ModelTestError("provider cost evidence is invalid")
    choices = result.get("choices") or []
    content = choices[0].get("message", {}).get("content") if choices else None
    return {
        "task": task, "model": model_id, "returned_model": returned or model_id,
        "latency_seconds": round(latency, 3), "usage": usage,
        "cost_reported": cost, "content_length": len(str(content or "")),
        "ok": True, "tested_at": time.time(),
        "catalog_context_length": int(spec.get("context_length") or 0),
        "supports_tools": "tools" in set(spec.get("supported_parameters") or []),
    }
