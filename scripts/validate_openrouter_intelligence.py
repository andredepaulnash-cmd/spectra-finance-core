#!/usr/bin/env python3
"""Phase 24G: live OpenRouter Intelligence validation for approved free models.

Never prints, logs, or serializes the OpenRouter credential. Sends bounded,
non-trading inference requests only to Architect-approved verified-$0 models.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from spectra_alpha2 import desktop, intelligence, model_catalog, model_tester  # noqa: E402
from spectra_alpha2.free_model_registry import FreeModelRegistry  # noqa: E402

TARGETS = (
    "google/gemma-4-31b-it:free",
    "nvidia/nemotron-3.5-lightning:free",
)
TASKS = ("basic", "reasoning", "structured", "tools", "context")
MAX_TOKENS = 512  # enough headroom for reasoning models to emit visible content


def preflight() -> tuple[str, dict]:
    """Return (credential, redacted report) or raise SystemExit on any failure."""
    key, source = desktop._read_api_key()
    if not key:
        raise SystemExit("PREFLIGHT FAILED: no OpenRouter credential in the existing Secret Service configuration")
    payload = model_catalog.fetch_catalog()
    by_id = {str(i.get("id")): i for i in payload["data"] if isinstance(i, dict)}
    registry = FreeModelRegistry()
    roster = set(registry.approved_models())
    report = {"credential_source": source, "credential_present": True,
              "catalog_models": len(by_id), "models": {}}
    for model_id in TARGETS:
        if model_id not in roster:
            raise SystemExit("PREFLIGHT FAILED: %s is not in the Architect-approved roster" % model_id)
        item = by_id.get(model_id)
        if item is None:
            raise SystemExit("PREFLIGHT FAILED: %s is absent from the live catalog" % model_id)
        record = model_catalog.classify_item(item)
        if not record.verified_free:
            raise SystemExit("PREFLIGHT FAILED: %s pricing is not verified $0: %s"
                             % (model_id, ",".join(record.reasons)))
        if record.availability != "available" or not (item.get("endpoints") or []):
            raise SystemExit("PREFLIGHT FAILED: %s has no available endpoint" % model_id)
        if not record.chat_compatible:
            raise SystemExit("PREFLIGHT FAILED: %s is not chat compatible" % model_id)
        report["models"][model_id] = {
            "in_roster": True, "exact_id": True,
            "prompt_price": record.prompt_price, "completion_price": record.completion_price,
            "verified_free": record.verified_free, "availability": record.availability,
            "endpoints": len(item.get("endpoints") or []), "chat": record.chat_compatible,
            "tools_advertised": record.supports_tools,
            "structured_advertised": record.supports_structured,
            "context_length": record.context_length,
        }
    report["provider"] = "openrouter"
    report["uses_exact_model_ids"] = True
    return key, report


def test_model(model_id: str, key: str) -> dict:
    results = []
    for task in TASKS:
        try:
            outcome = model_tester.run_test(model_id, key, task=task, max_tokens=MAX_TOKENS)
            identity_ok = outcome["returned_model"] == model_id
            zero_cost = outcome["cost_reported"] in (None, 0, "0")
            if task == "structured":
                demonstrated = outcome["json_valid"]
            elif task == "tools":
                demonstrated = outcome["tool_calls_demonstrated"] > 0
            else:
                demonstrated = outcome["content_length"] > 0
            results.append({"task": task, "ok": True, "demonstrated": bool(demonstrated and identity_ok and zero_cost),
                            "returned_model": outcome["returned_model"],
                            "identity_ok": identity_ok, "zero_cost": zero_cost,
                            "max_tokens": MAX_TOKENS,
                            "latency_seconds": outcome["latency_seconds"],
                            "usage": outcome["usage"],
                            "cost_reported": outcome["cost_reported"],
                            "content_length": outcome["content_length"],
                            "tool_calls_demonstrated": outcome["tool_calls_demonstrated"],
                            "json_valid": outcome["json_valid"],
                            "catalog_context_length": outcome["catalog_context_length"],
                            "tools_advertised": outcome["supports_tools_advertised"]})
        except Exception as exc:
            results.append({"task": task, "ok": False, "inconclusive": True, "demonstrated": False,
                            "error": type(exc).__name__ + ": " + str(exc)[:240]})
    # One repeat of a basic prompt for response-consistency evidence only.
    try:
        first = model_tester.run_test(model_id, key, task="basic", max_tokens=MAX_TOKENS)
        second = model_tester.run_test(model_id, key, task="basic", max_tokens=MAX_TOKENS)
        results.append({"task": "consistency", "ok": True,
                        "demonstrated": first["returned_model"] == model_id == second["returned_model"]
                        and first["content_length"] > 0 and second["content_length"] > 0
                        and first["cost_reported"] in (None, 0, "0")
                        and second["cost_reported"] in (None, 0, "0"),
                        "same_returned_model": first["returned_model"] == second["returned_model"],
                        "same_content_length": first["content_length"] == second["content_length"],
                        "latencies": [first["latency_seconds"], second["latency_seconds"]],
                        "cost_reported": [first["cost_reported"], second["cost_reported"]],
                        "usage": [first["usage"], second["usage"]]})
    except Exception as exc:
        results.append({"task": "consistency", "ok": False, "inconclusive": True, "demonstrated": False,
                        "error": type(exc).__name__ + ": " + str(exc)[:240]})
    demonstrated = sum(1 for r in results if r.get("demonstrated"))
    score = round(100 * demonstrated / len(results))
    return {"model": model_id, "results": results, "score": score,
            "requests_ok": sum(1 for r in results if r.get("ok")),
            "demonstrated": demonstrated, "tested_at": time.time()}


def orchestrator_validation(key: str, registry: FreeModelRegistry) -> dict:
    """Exercise the real routing path; no mocked inference in this section."""
    desktop.APPROVED_FREE_MODELS = frozenset(registry.approved_models())
    orch = intelligence.IntelligenceOrchestrator(
        approved_models=frozenset(registry.approved_models()),
        metadata_loader=desktop._openrouter_models,
        request_fn=desktop._provider_request_detailed,
        metrics_path=Path("/tmp/opencode/phase24g_metrics.json"),
    )
    runs = []
    for message in ("Hello, reply with the single word ready.",
                    "In two sentences, explain why a fee-adjusted exit target differs from price appreciation."):
        result = orch.respond(key, message)
        trace = result["trace"]
        runs.append({
            "task": trace.get("task"), "outcome": trace.get("outcome"),
            "selected": trace.get("selected"),
            "attempts": [{"model": a["model"], "error": a.get("error")} for a in trace.get("attempts", [])],
            "selected_in_approved_roster": trace.get("selected") in set(registry.approved_models()),
            "ok": result["ok"],
        })
    return {"runs": runs}


def failover_validation(registry: FreeModelRegistry) -> dict:
    """Prove failover never leaves the approved roster and both-fail is unavailable."""
    approved = frozenset(registry.approved_models())
    calls = []

    def request_fn(api_key, model, messages, *, max_tokens, timeout):
        calls.append(model)
        return {"content": None, "error": "network_failure", "usage": {}}

    orch = intelligence.IntelligenceOrchestrator(
        approved_models=approved, metadata_loader=desktop._openrouter_models,
        request_fn=request_fn, metrics_path=Path("/tmp/opencode/phase24g_failover_metrics.json"))
    result = orch.respond("test-key-not-real", "hello")
    return {"attempted_models": calls, "all_in_roster": bool(calls) and all(c in approved for c in calls),
            "outcome": result["trace"]["outcome"], "ok": result["ok"],
            "no_paid_fallback": all(c in approved for c in calls)}


def main() -> None:
    key, preflight_report = preflight()
    registry = FreeModelRegistry()
    report = {"generated_at": time.time(), "preflight": preflight_report,
              "individual_tests": [], "orchestrator": {}, "failover": {}, "persistence": {}}
    for model_id in TARGETS:
        outcome = test_model(model_id, key)
        registry.record_test(model_id, outcome["results"], outcome["score"],
                             now=outcome["tested_at"])
        redacted = {"model": model_id, "score": outcome["score"],
                    "requests_ok": outcome["requests_ok"], "demonstrated": outcome["demonstrated"],
                    "tested_at": outcome["tested_at"],
                    "results": [{k: v for k, v in r.items() if k != "content"} for r in outcome["results"]]}
        report["individual_tests"].append(redacted)
    report["orchestrator"] = orchestrator_validation(key, registry)
    report["failover"] = failover_validation(registry)
    reread = FreeModelRegistry(registry.path)
    report["persistence"] = {"path": str(registry.path),
                             "tested": reread.audit()["tested"],
                             "last_tests": {m["id"]: m.get("last_test")
                                            for m in reread.audit()["models"] if m["id"] in TARGETS}}
    out = Path("/tmp/opencode/phase24g_validation.json")
    out.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps({
        "preflight": preflight_report,
        "individual": [{"model": t["model"], "score": t["score"],
                        "requests_ok": t["requests_ok"], "demonstrated": t["demonstrated"],
                        "tasks": [{"task": r["task"], "ok": r.get("ok"),
                                   "demonstrated": r.get("demonstrated"),
                                   "error": r.get("error")} for r in t["results"]]}
                       for t in report["individual_tests"]],
        "orchestrator": report["orchestrator"],
        "failover": report["failover"],
        "persistence": report["persistence"],
        "report_file": str(out),
    }, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
