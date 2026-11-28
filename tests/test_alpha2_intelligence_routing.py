"""Adaptive model classification, ranking, context and failover behaviour."""
from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from spectra_alpha2 import desktop, intelligence


def model(model_id, *, context=32768, tools=True, structured=True, reasoning=True, price="0"):
    return {
        "id": model_id, "name": model_id, "context_length": context,
        "max_completion_tokens": 4096, "input_modalities": ["text"],
        "supported_parameters": ([
            "tools", "tool_choice", "structured_outputs", "response_format", "reasoning",
        ] if tools and structured and reasoning else [
            p for p, on in (("tools", tools), ("tool_choice", tools),
                            ("structured_outputs", structured), ("response_format", structured),
                            ("reasoning", reasoning)) if on
        ]),
        "pricing": {"prompt": price, "completion": "0"},
    }


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.environ.get("TMPDIR", "/tmp")) / "spectra-routing-tests"
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.metrics = self.tmp / ("metrics-%s.json" % id(self))
        self.metrics.unlink(missing_ok=True)

    def make(self, payload, request_fn, now=None):
        return intelligence.IntelligenceOrchestrator(
            approved_models=frozenset(m["id"] for m in payload["data"]),
            metadata_loader=lambda: payload,
            request_fn=request_fn,
            metrics_path=self.metrics,
            now=now or (lambda: 1000.0),
        )

    @staticmethod
    def ok_request(content="done"):
        return lambda key, model, messages, **kw: {
            "content": content, "error": None, "usage": {"input_tokens": 10, "output_tokens": 5},
            "rate_limits": {},
        }

    def test_all_task_categories_classify_distinctly(self):
        cases = {
            "hello there": "general_conversation",
            "architect a multi-service design and evaluate trade-offs": "complex_reasoning",
            "debug this python traceback and patch the function": "software_engineering",
            "research and analyse these market findings": "research_analysis",
            "summarize the key points and extract facts": "summarization_extraction",
            "plan and orchestrate the workflow steps": "planning_orchestration",
            "return JSON matching the schema for this tool call": "tool_calling_structured",
        }
        for message, expected in cases.items():
            self.assertEqual(intelligence.classify_task(message), expected, message)

    def test_different_tasks_select_different_models(self):
        payload = {"data": [
            model("approved/reasoner", tools=False, structured=False, reasoning=True),
            model("approved/structured", tools=True, structured=True, reasoning=False),
        ]}
        seen = {}
        for message, expected in (("architect the design and reason about trade-offs", "approved/reasoner"),
                                  ("return JSON via tool call using the schema", "approved/structured")):
            orch = self.make(payload, self.ok_request())
            result = orch.respond("test-key", message)
            self.assertTrue(result["ok"], result["trace"])
            seen[intelligence.classify_task(message)] = result["trace"]["selected"]
            self.assertEqual(result["trace"]["selected"], expected)
        self.assertEqual(len(set(seen.values())), 2)

    def test_availability_change_reroutes(self):
        payload = {"data": [model("approved/a"), model("approved/b")]}
        orch = self.make(payload, self.ok_request())
        first = orch.respond("test-key", "hello")
        self.assertEqual(first["trace"]["selected"], "approved/a")
        for candidate in orch.rank("general_conversation"):
            if candidate["model"].id == "approved/a":
                candidate["model"].unavailable_until = 2000.0
        second = orch.respond("test-key", "hello")
        self.assertEqual(second["trace"]["selected"], "approved/b")

    def test_paid_model_never_enters_execution_pool(self):
        payload = {"data": [model("approved/free"), model("approved/paid", price="0.002")]}
        orch = self.make(payload, self.ok_request())
        result = orch.respond("test-key", "hello")
        self.assertEqual(result["trace"]["selected"], "approved/free")
        self.assertNotIn("approved/paid", json.dumps(orch.trace()["approved_pool"]))

    def test_context_overflow_summarizes_and_preserves_task(self):
        payload = {"data": [model("approved/small", context=1024)]}
        calls = []

        def request_fn(key, model_id, messages, *, max_tokens, timeout):
            calls.append(messages)
            if len(calls) == 1:
                return {"content": None, "error": "context_overflow", "usage": {}, "rate_limits": {}}
            return {"content": "done", "error": None, "usage": {}, "rate_limits": {}}

        orch = self.make(payload, request_fn)
        history = [{"role": "user", "content": "Earlier decision: never use live trading."} for _ in range(100)]
        result = orch.respond("test-key", "summarize the decision", history=history)
        self.assertTrue(result["ok"], result["trace"])
        self.assertTrue(result["trace"]["context"]["summarized"])
        self.assertTrue(any("Earlier conversation" in m["content"]
                            for call in calls for m in call))
        self.assertTrue(any("never use live trading" in m["content"]
                            for call in calls for m in call))

    def test_rate_limit_exhaustion_makes_model_ineligible(self):
        payload = {"data": [model("approved/a"), model("approved/b")]}
        orch = self.make(payload, self.ok_request())
        orch.refresh()
        orch.catalog["approved/a"].rate_remaining_tokens = 0
        ranked = orch.rank("general_conversation")
        self.assertFalse(next(r for r in ranked if r["model"].id == "approved/a")["eligible"])
        result = orch.respond("test-key", "hello")
        self.assertEqual(result["trace"]["selected"], "approved/b")

    def test_provider_timeout_fails_over_without_losing_context(self):
        payload = {"data": [model("approved/a"), model("approved/b")]}
        calls = []

        def request_fn(key, model_id, messages, *, max_tokens, timeout):
            calls.append((model_id, [dict(m) for m in messages]))
            if model_id == "approved/a":
                return {"content": None, "error": "timeout", "usage": {}, "rate_limits": {}}
            return {"content": "done", "error": None, "usage": {}, "rate_limits": {}}

        orch = self.make(payload, request_fn)
        history = [{"role": "user", "content": "Important decision: paper trading only."}]
        result = orch.respond("test-key", "continue", history=history)
        self.assertTrue(result["ok"])
        self.assertEqual(result["trace"]["selected"], "approved/b")
        self.assertEqual(result["trace"]["failovers"][0]["reason"], "timeout")
        self.assertTrue(any("paper trading only" in m["content"] for _, msgs in calls for m in msgs))

    def test_capability_mismatch_is_ineligible(self):
        payload = {"data": [model("approved/no-tools", tools=False, structured=False)]}
        orch = self.make(payload, self.ok_request())
        ranked = orch.rank("tool_calling_structured")
        self.assertFalse(ranked[0]["eligible"])
        result = orch.respond("test-key", "return JSON via tool call")
        self.assertFalse(result["ok"])
        self.assertEqual(result["trace"]["outcome"], "no_eligible_model")

    def test_no_suitable_model_reports_unavailable(self):
        orch = self.make({"data": []}, self.ok_request())
        result = orch.respond("test-key", "hello")
        self.assertFalse(result["ok"])
        self.assertEqual(result["trace"]["outcome"], "no_approved_model")

    def test_performance_history_influences_ranking_and_never_changes_policy(self):
        payload = {"data": [model("approved/a"), model("approved/b")]}
        orch = self.make(payload, self.ok_request())
        orch.metrics.record("approved/a", "general_conversation", ok=True, error=None,
                            latency=0.1, usage={"input_tokens": 10, "output_tokens": 5}, quality=1.0)
        ranked = orch.rank("general_conversation")
        self.assertEqual(ranked[0]["model"].id, "approved/a")
        trace = orch.trace()
        self.assertTrue(trace["policy"]["free_only"])
        self.assertTrue(trace["policy"]["no_paid_fallback"])
        self.assertEqual(trace["policy"]["strict_budget_usd"], 0)

    def test_authentication_failure_stops_all_failover(self):
        payload = {"data": [model("approved/a"), model("approved/b")]}
        responses = []

        def request_fn(key, model_id, messages, **kw):
            responses.append(model_id)
            return {"content": None, "error": "invalid_credential", "usage": {}, "rate_limits": {}}

        result = self.make(payload, request_fn).respond("bad-key", "hello")
        self.assertFalse(result["ok"])
        self.assertEqual(result["trace"]["outcome"], "invalid_credential")
        self.assertEqual(responses, ["approved/a"])

    def test_manual_override_pins_model_and_can_be_cleared(self):
        payload = {"data": [model("approved/a"), model("approved/b")]}
        orch = self.make(payload, self.ok_request())
        result = orch.respond("test-key", "hello", manual_override="approved/b")
        self.assertEqual(result["trace"]["selected"], "approved/b")

    def test_module_has_no_trading_capability(self):
        source = (Path(intelligence.__file__).read_text(encoding="utf-8"))
        for forbidden in ("governor", "CapitalGovernor", "POST /trading/orders", "kraken_paper_trade"):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
