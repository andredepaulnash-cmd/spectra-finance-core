"""Adaptive, free-only model orchestration for Spectra Intelligence.

This module is deliberately independent of the trading Core. It classifies a
task, verifies free eligibility from provider metadata, ranks only approved
models, manages request context, and records routing performance. It has no
order, capital, or authorization capability.
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable

TASK_SPECS: dict[str, dict] = {
    "general_conversation": {
        "label": "General conversation",
        "required": set(),
        "preferred": {"reasoning": 2, "structured": 1},
        "reserve_output": 400,
        "description": "Ordinary explanation and dialogue.",
    },
    "complex_reasoning": {
        "label": "Complex reasoning and architecture",
        "required": {"reasoning"},
        "preferred": {"reasoning": 12, "structured": 3},
        "reserve_output": 1200,
        "description": "Multi-step reasoning, design trade-offs, architecture decisions.",
    },
    "software_engineering": {
        "label": "Software development and debugging",
        "required": {"reasoning"},
        "preferred": {"tools": 6, "structured": 5, "reasoning": 8},
        "reserve_output": 1200,
        "description": "Code changes, diagnosis, tests, tracebacks.",
    },
    "research_analysis": {
        "label": "Research and analysis",
        "required": {"reasoning"},
        "preferred": {"reasoning": 8, "structured": 2},
        "reserve_output": 1000,
        "description": "Evidence gathering, comparison, interpretation of data.",
    },
    "summarization_extraction": {
        "label": "Summarization and extraction",
        "required": set(),
        "preferred": {"structured": 6, "reasoning": 1},
        "reserve_output": 600,
        "description": "Condensing text or extracting structured facts.",
    },
    "planning_orchestration": {
        "label": "Planning and orchestration",
        "required": {"reasoning", "structured"},
        "preferred": {"tools": 8, "structured": 8, "reasoning": 8},
        "reserve_output": 1000,
        "description": "Sequencing work, dependency and workflow planning.",
    },
    "tool_calling_structured": {
        "label": "Tool calling and structured output",
        "required": {"tools", "structured"},
        "preferred": {"tools": 12, "structured": 12},
        "reserve_output": 600,
        "description": "Schema-bound output or tool/function invocation.",
    },
}

SYSTEM_PROMPT = (
    "You are Spectra, the AI intelligence of Spectra Finance Alpha 2.0. "
    "You are a financial analysis assistant. You do not execute trades. "
    "You analyze, explain, and recommend. Paper trading only. Be concise and professional."
)

# Failure taxonomy. set() means never retry the same model.
FAILURE_TAXONOMY = {
    "invalid_credential": ("authentication", False, 0),
    "paid_requirement": ("financial_policy", False, 0),
    "cost_verification_failed": ("financial_policy", False, 0),
    "model_substitution": ("financial_policy", False, 0),
    "no_approved_model": ("financial_policy", False, 0),
    "unsupported_capability": ("capability", False, 0),
    "malformed_request": ("request", False, 0),
    "rate_limited": ("rate_limit", False, 60),
    "provider_outage": ("provider", False, 60),
    "network_failure": ("network", True, 30),
    "timeout": ("timeout", True, 30),
    "context_overflow": ("context", True, 0),
    "no_choices": ("response", False, 15),
    "empty_content": ("response", True, 10),
    "tool_call_only": ("response", True, 10),
    "provider_error": ("provider", True, 15),
}

DETAIL = {
    "no_credential": "No OpenRouter credential is configured. Add one in Settings → Intelligence Configuration.",
    "no_approved_model": "No approved, verified-free model is available. Intelligence is unavailable.",
    "invalid_credential": "OpenRouter rejected the credential (invalid or unauthorized key).",
    "paid_requirement": "OpenRouter requested payment. No paid fallback is permitted; nothing was charged.",
    "cost_verification_failed": "Current $0 pricing could not be verified for the exact model. No request was sent.",
    "model_substitution": "The provider returned a different model than the one authorized. Rejected.",
    "rate_limited": "OpenRouter rate-limited the request. Try again later.",
    "provider_outage": "OpenRouter returned a server error (provider outage).",
    "network_failure": "Network failure while contacting OpenRouter.",
    "timeout": "OpenRouter request timed out.",
    "context_overflow": "Request exceeded the model context window.",
    "unsupported_capability": "The model lacks a capability required by this task.",
    "malformed_request": "OpenRouter rejected the request format.",
    "no_choices": "OpenRouter returned no completion choices.",
    "empty_content": "The model returned no usable text. Another approved free model was tried.",
    "tool_call_only": "The model returned only a tool call with no text; application capabilities handled the request.",
    "provider_error": "OpenRouter returned an unexpected error.",
    "all_models_failed": "All approved free models failed. Intelligence is unavailable; no paid fallback was used.",
}


def explain(reason: str | None) -> str:
    return DETAIL.get(reason or "provider_error", DETAIL["provider_error"])


def estimate_tokens(text: str) -> int:
    """Conservative heuristic (~4 chars/token); never presented as provider usage."""
    return max(1, math.ceil(len(text or "") / 4))


def classify_task(message: str, requires_tools: bool = False) -> str:
    text = (message or "").lower()
    if requires_tools or re.search(
        r"\b(json schema|structured output|function call|tool call|tool calling|"
        r"return json|output schema|function calling)\b", text):
        return "tool_calling_structured"
    if re.search(r"\b(plan|planning|orchestrate|workflow|sequence|steps|schedule|roadmap)\b", text):
        return "planning_orchestration"
    if re.search(r"\b(architect|architecture|design|trade[- ]?off|reason about|prove|derive|complex reasoning|evaluate alternatives)\b", text):
        return "complex_reasoning"
    if re.search(r"\b(code|debug|bug|traceback|python|function|pytest|compile|implement|refactor|error)\b", text):
        return "software_engineering"
    if re.search(r"\b(research|analy[sz]e|compare|evidence|paper|market data|investigate|findings)\b", text):
        return "research_analysis"
    if re.search(r"\b(summarize|summary|extract|tldr|key points|condense|bullet points)\b", text):
        return "summarization_extraction"
    return "general_conversation"


def _zero_price(value: object) -> bool | None:
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return amount == 0


@dataclass
class ModelInfo:
    id: str
    name: str
    context_length: int
    max_output: int
    modalities: tuple[str, ...]
    supports_tools: bool
    supports_structured: bool
    supports_reasoning: bool
    prompt_price: str
    completion_price: str
    verified_free: bool
    verified_at: float
    rate_remaining_tokens: int | None = None
    rate_remaining_requests: int | None = None
    unavailable_until: float = 0.0
    last_error: str | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id, "name": self.name, "context_length": self.context_length,
            "max_output": self.max_output, "modalities": list(self.modalities),
            "supports_tools": self.supports_tools,
            "supports_structured": self.supports_structured,
            "supports_reasoning": self.supports_reasoning,
            "prompt_price": self.prompt_price, "completion_price": self.completion_price,
            "verified_free": self.verified_free, "verified_at": self.verified_at,
            "rate_remaining_tokens": self.rate_remaining_tokens,
            "rate_remaining_requests": self.rate_remaining_requests,
            "provider_healthy": self.unavailable_until <= time.time(),
            "last_error": self.last_error,
        }


def parse_catalog(payload: dict, approved_ids: frozenset[str], verified_at: float | None = None
                  ) -> tuple[dict[str, ModelInfo], list[dict], list[str]]:
    """Build the verified-free approved pool. Discovered free models stay inactive."""
    verified_at = verified_at or time.time()
    models: dict[str, ModelInfo] = {}
    discovered: list[dict] = []
    seen: set[str] = set()
    for item in (payload or {}).get("data", []):
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "")
        if not model_id:
            continue
        seen.add(model_id)
        pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
        prompt_ok = _zero_price(pricing.get("prompt"))
        completion_ok = _zero_price(pricing.get("completion"))
        if prompt_ok is not True or completion_ok is not True:
            continue  # paid or unverifiable pricing is never executable
        params = set(item.get("supported_parameters") or [])
        top = item.get("top_provider") if isinstance(item.get("top_provider"), dict) else {}
        modalities = tuple(item.get("input_modalities") or (["text"] if item.get("modality") in (None, "text") else [str(item.get("modality"))]))
        candidate = ModelInfo(
            id=model_id,
            name=str(item.get("name") or model_id),
            context_length=int(item.get("context_length") or top.get("context_length") or 0),
            max_output=int(item.get("max_completion_tokens") or top.get("max_completion_tokens") or 0),
            modalities=modalities,
            supports_tools="tools" in params and "tool_choice" in params,
            supports_structured="structured_outputs" in params or "response_format" in params,
            supports_reasoning="reasoning" in params or "reasoning_effort" in params,
            prompt_price=str(pricing.get("prompt")), completion_price=str(pricing.get("completion")),
            verified_free=True, verified_at=verified_at,
        )
        if model_id in approved_ids:
            models[model_id] = candidate
        else:
            discovered.append({
                "id": model_id, "context_length": candidate.context_length,
                "supports_tools": candidate.supports_tools,
                "supports_structured": candidate.supports_structured,
                "approved": False,
            })
    missing = sorted(m for m in approved_ids if m not in seen)
    unverified = sorted(m for m in approved_ids if m in seen and m not in models)
    return models, discovered, missing + unverified


class MetricsStore:
    """Local, non-secret performance history used only for routing quality."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def load(self) -> dict:
        with self.lock:
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else {}
            except (OSError, json.JSONDecodeError):
                return {}

    def save(self, data: dict) -> None:
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                self.path.chmod(0o600)
            except OSError:
                pass
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2)

    def record(self, model_id: str, task: str, *, ok: bool, error: str | None,
               latency: float, usage: dict, quality: float = 1.0) -> None:
        data = self.load()
        entry = data.setdefault(model_id, {
            "successes": 0, "failures": 0, "failure_reasons": {}, "latency_samples": [],
            "input_tokens": [], "output_tokens": [], "task_successes": {}, "quality": [],
        })
        if ok:
            entry["successes"] += 1
            entry["task_successes"][task] = entry["task_successes"].get(task, 0) + 1
            entry["quality"].append(quality)
        else:
            entry["failures"] += 1
            if error:
                entry["failure_reasons"][error] = entry["failure_reasons"].get(error, 0) + 1
        entry["latency_samples"] = (entry["latency_samples"] + [latency])[-30:]
        if usage.get("input_tokens"):
            entry["input_tokens"] = (entry["input_tokens"] + [usage["input_tokens"]])[-30:]
        if usage.get("output_tokens"):
            entry["output_tokens"] = (entry["output_tokens"] + [usage["output_tokens"]])[-30:]
        self.save(data)

    @staticmethod
    def stats(entry: dict | None) -> dict:
        entry = entry or {}
        successes, failures = entry.get("successes", 0), entry.get("failures", 0)
        total = successes + failures
        latencies = entry.get("latency_samples") or []
        inputs = entry.get("input_tokens") or []
        qualities = entry.get("quality") or []
        return {
            "successes": successes, "failures": failures,
            "success_rate": round(successes / total, 3) if total else None,
            "mean_latency_seconds": round(sum(latencies) / len(latencies), 3) if latencies else None,
            "mean_input_tokens": round(sum(inputs) / len(inputs), 1) if inputs else None,
            "quality": round(sum(qualities) / len(qualities), 3) if qualities else None,
            "failure_reasons": entry.get("failure_reasons", {}),
        }


@dataclass
class ContextPlan:
    messages: list[dict]
    estimated_input_tokens: int
    reserve_output_tokens: int
    remaining_tokens: int
    summarized: bool = False
    dropped_messages: int = 0


def _extractive_summary(messages: list[dict], char_budget: int) -> str:
    kept = []
    for message in messages:
        content = str(message.get("content") or "").strip()
        if not content:
            continue
        important = [line.strip() for line in content.splitlines()
                     if re.search(r"\b(decid|approved|must|never|always|policy|architecture|task|conclusion)\b",
                                  line, re.IGNORECASE)]
        snippet = (" | ".join(important[:3]) or content)[:240]
        kept.append(f"{message.get('role', 'message')}: {snippet}")
    return (" Earlier conversation: " + " ".join(kept))[:max(120, char_budget)]


def plan_context(system_prompt: str, history: list[dict] | None, message: str,
                 context_length: int, reserve_output: int) -> ContextPlan:
    """Fit system instructions + active task into the model context window."""
    history = [m for m in (history or []) if isinstance(m, dict) and m.get("role") in {"user", "assistant"}]
    reserve_output = max(1, reserve_output)
    budget = max(0, context_length - reserve_output)
    base = [{"role": "system", "content": system_prompt}]
    full = base + history + [{"role": "user", "content": message}]
    estimated = sum(estimate_tokens(str(m.get("content") or "")) for m in full)
    if estimated <= budget:
        return ContextPlan(full, estimated, reserve_output, budget - estimated)
    # Summarize older history; keep the system instructions and active task state.
    keep = history[-4:]
    older = history[:-4]
    messages = list(base)
    if older:
        messages.append({"role": "system", "content": _extractive_summary(older, budget * 3 // 2)})
    messages.extend(keep)
    messages.append({"role": "user", "content": message})
    estimated = sum(estimate_tokens(str(m.get("content") or "")) for m in messages)
    return ContextPlan(messages, estimated, reserve_output, max(0, budget - estimated),
                       summarized=True, dropped_messages=len(older))


class IntelligenceOrchestrator:
    """Selects, routes, and learns; never authorizes capital or orders."""

    def __init__(self, approved_models, metadata_loader: Callable[[], dict],
                 request_fn: Callable, metrics_path: Path, *, now: Callable[[], float] = time.time):
        self.approved = frozenset(approved_models)
        self.metadata_loader = metadata_loader
        self.request_fn = request_fn
        self.metrics = MetricsStore(Path(metrics_path))
        self.now = now
        self.catalog: dict[str, ModelInfo] = {}
        self.discovered: list[dict] = []
        self.missing: list[str] = []
        self.unverified: list[str] = []
        self.verified_at = 0.0
        self.last_trace: dict = {}
        self._trace_lock = threading.Lock()

    def refresh(self, force: bool = False) -> bool:
        if self.catalog and not force and self.now() - self.verified_at < 3600:
            return True
        try:
            payload = self.metadata_loader()
        except Exception:
            return bool(self.catalog)  # last verified snapshot only
        models, discovered, problems = parse_catalog(payload, self.approved, self.now())
        # Stale/unverified entries never remain executable.
        self.catalog = models
        self.discovered = discovered
        seen = {m["id"] for m in discovered} | set(models)
        self.missing = sorted(m for m in problems if m not in seen)
        self.unverified = sorted(m for m in problems if m in seen)
        self.verified_at = self.now()
        return bool(models)

    def rank(self, task: str, *, manual_override: str | None = None,
             context_needed: int = 0, reserve_output: int = 0) -> list[dict]:
        if not self.catalog:
            self.refresh()
        spec = TASK_SPECS[task]
        required = set(spec["required"])
        now = self.now()
        metrics_data = self.metrics.load()
        ranked = []
        for model in self.catalog.values():
            if not model.verified_free:
                continue
            score, reasons = 100.0, []
            eligible = True
            if manual_override:
                if model.id != manual_override:
                    continue
                score += 1000
                reasons.append("explicit Architect override")
            for capability in required:
                available = {
                    "tools": model.supports_tools,
                    "structured": model.supports_structured,
                    "reasoning": model.supports_reasoning,
                }.get(capability, True)
                if not available:
                    eligible = False
                    reasons.append(f"missing required capability: {capability}")
                else:
                    score += 10
                    reasons.append(f"supports {capability}")
            if not model.context_length or context_needed + reserve_output > model.context_length:
                # Still usable after history summarization; heavily penalized so
                # a roomier eligible model wins when one exists.
                score -= 60
                reasons.append("context budget exceeded (summarization required)")
            else:
                headroom = model.context_length - context_needed - reserve_output
                score += min(15, headroom / max(1, model.context_length) * 15)
                reasons.append(f"context headroom {headroom}")
            if model.unavailable_until > now:
                eligible = False
                reasons.append("provider marked unavailable")
            if model.rate_remaining_tokens == 0 or model.rate_remaining_requests == 0:
                eligible = False
                reasons.append("rate limit exhausted")
            elif model.rate_remaining_tokens is not None and model.rate_remaining_tokens < reserve_output * 2:
                score -= 20
                reasons.append("low remaining rate-limit tokens")
            stats = MetricsStore.stats(metrics_data.get(model.id))
            if stats["success_rate"] is not None:
                score += stats["success_rate"] * 20
                reasons.append(f"reliability {stats['success_rate']}")
            if stats["mean_latency_seconds"] is not None:
                score -= min(20, stats["mean_latency_seconds"] * 2)
                reasons.append(f"latency {stats['mean_latency_seconds']}s")
            if stats["quality"] is not None:
                score += stats["quality"] * 10
                reasons.append(f"quality {stats['quality']}")
            for capability, weight in spec["preferred"].items():
                supported = {
                    "tools": model.supports_tools, "structured": model.supports_structured,
                    "reasoning": model.supports_reasoning,
                }.get(capability, False)
                if supported:
                    score += weight
                    reasons.append(f"preferred {capability}")
            ranked.append({"model": model, "score": round(score, 2),
                           "eligible": eligible, "reasons": reasons})
        ranked.sort(key=lambda item: item["score"], reverse=True)
        return ranked

    def _set_trace(self, trace: dict) -> None:
        with self._trace_lock:
            self.last_trace = trace

    def trace(self, limit: int = 20) -> dict:
        # Refresh only when no verified snapshot exists; Settings must not
        # present stale or assumed pricing as verified.
        if not self.catalog and not self.verified_at:
            self.refresh()
        data = self.metrics.load()
        failovers = []
        for model_id, entry in data.items():
            for reason, count in (entry.get("failure_reasons") or {}).items():
                failovers.append({"model": model_id, "reason": reason, "count": count})
        failovers.sort(key=lambda item: item["count"], reverse=True)
        with self._trace_lock:
            last = dict(self.last_trace)
        return {
            "automatic_selection": True,
            "verified_at": self.verified_at,
            "approved_pool": [m.to_dict() for m in self.catalog.values()],
            "discovered_unapproved": self.discovered,
            "unavailable_or_unverified_approved": self.missing + self.unverified,
            "last_decision": last,
            "recent_failures": failovers[:limit],
            "policy": {"free_only": True, "no_paid_fallback": True, "strict_budget_usd": 0,
                       "pricing_verified_before_execution": True},
        }

    def respond(self, api_key: str | None, message: str, *, history: list[dict] | None = None,
                requires_tools: bool = False, manual_override: str | None = None,
                max_models: int = 5) -> dict:
        task = classify_task(message, requires_tools)
        spec = TASK_SPECS[task]
        trace: dict = {
            "task": task, "task_description": spec["label"], "why": [],
            "candidates": [], "attempts": [], "failovers": [], "outcome": None,
        }
        if not api_key:
            trace["outcome"] = "no_credential"
            self._set_trace(trace)
            return {"reply": explain("no_credential"), "trace": trace, "ok": False}
        self.refresh()
        if not self.catalog:
            trace["outcome"] = "no_approved_model"
            trace["why"] = ["no approved model with verified $0 pricing"]
            self._set_trace(trace)
            return {"reply": explain("no_approved_model"), "trace": trace, "ok": False}
        base_input = sum(estimate_tokens(str(m.get("content") or "")) for m in (history or []))
        ranked = self.rank(task, manual_override=manual_override,
                           context_needed=base_input + estimate_tokens(message),
                           reserve_output=spec["reserve_output"])
        trace["candidates"] = [
            {"model": item["model"].id, "score": item["score"],
             "eligible": item["eligible"], "reasons": item["reasons"][:8]}
            for item in ranked
        ]
        chosen = [item["model"] for item in ranked if item["eligible"]][:max_models]
        if not chosen:
            trace["outcome"] = "no_eligible_model"
            trace["why"] = ["all approved models ineligible for this task or context"]
            self._set_trace(trace)
            return {"reply": explain("no_approved_model"), "trace": trace, "ok": False}
        plan = plan_context(SYSTEM_PROMPT, history, message,
                            chosen[0].context_length, spec["reserve_output"])
        trace["context"] = {"model": chosen[0].id, "context_window": chosen[0].context_length,
                            "estimated_input_tokens": plan.estimated_input_tokens,
                            "reserved_output_tokens": plan.reserve_output_tokens,
                            "remaining_tokens": plan.remaining_tokens,
                            "summarized": plan.summarized,
                            "dropped_messages": plan.dropped_messages}
        trace["why"] = [f"classified as {task}", f"best eligible model: {chosen[0].id}"]
        for model in chosen:
            for attempt in range(2):
                started = self.now()
                result = self.request_fn(api_key, model.id, plan.messages,
                                         max_tokens=min(spec["reserve_output"], model.max_output or spec["reserve_output"]),
                                         timeout=30)
                result = result or {}
                latency = max(0.0, self.now() - started)
                error = result.get("error")
                usage = result.get("usage") or {}
                if result.get("rate_limits"):
                    model.rate_remaining_tokens = result["rate_limits"].get("remaining_tokens")
                    model.rate_remaining_requests = result["rate_limits"].get("remaining_requests")
                trace["attempts"].append({"model": model.id, "error": error,
                                          "latency_seconds": round(latency, 3), "usage": usage})
                content = str(result.get("content") or "").strip()
                tool_calls = result.get("tool_calls") or []
                if error is None and not content:
                    # An empty completion is a failure, never a success with a
                    # placeholder reply. A tool-call-only completion is recorded
                    # as such; application capabilities, not the model, handle it.
                    error = "tool_call_only" if tool_calls else "empty_content"
                    trace["attempts"][-1].update(
                        {"error": error, "empty_content": True, "tool_calls": len(tool_calls)})
                if error is None:
                    self.metrics.record(model.id, task, ok=True, error=None,
                                        latency=latency, usage=usage)
                    trace["outcome"] = "success"
                    trace["selected"] = model.id
                    trace["why"].append(f"completed successfully on {model.id}")
                    trace["usage"] = usage
                    self._set_trace(trace)
                    return {"reply": content, "trace": trace, "ok": True}
                category, retryable, cooldown = FAILURE_TAXONOMY.get(error, ("provider", True, 15))
                self.metrics.record(model.id, task, ok=False, error=error,
                                    latency=latency, usage=usage)
                if cooldown:
                    model.unavailable_until = self.now() + cooldown
                model.last_error = error
                trace["failovers"].append({"from": model.id, "reason": error,
                                           "category": category, "retryable": retryable})
                if error == "context_overflow" and attempt == 0:
                    retry_history = history if not plan.summarized else history[-2:]
                    plan = plan_context(SYSTEM_PROMPT, retry_history, message,
                                        model.context_length, spec["reserve_output"])
                    trace["context"] = {"model": model.id, "context_window": model.context_length,
                                        "estimated_input_tokens": plan.estimated_input_tokens,
                                        "reserved_output_tokens": plan.reserve_output_tokens,
                                        "remaining_tokens": plan.remaining_tokens,
                                        "summarized": True,
                                        "dropped_messages": plan.dropped_messages}
                    trace["why"].append("summarized older history and retried once")
                    continue
                if error == "invalid_credential" or error == "paid_requirement":
                    trace["outcome"] = error
                    self._set_trace(trace)
                    return {"reply": explain(error), "trace": trace, "ok": False}
                break
        trace["outcome"] = "all_models_failed"
        self._set_trace(trace)
        return {"reply": explain("all_models_failed"), "trace": trace, "ok": False}

    def test(self, api_key: str | None) -> dict:
        result = self.respond(api_key, "Reply with the single word: ready",
                              requires_tools=False, max_models=3)
        trace = result["trace"]
        return {"ok": result["ok"], "reason": trace.get("outcome"),
                "detail": result["reply"], "model": trace.get("selected"),
                "task": trace.get("task"), "trace": trace}
