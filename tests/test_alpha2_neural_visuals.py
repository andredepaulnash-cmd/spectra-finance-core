"""Phase 33/34: read-only checks for the desktop neural visualization layer."""
from __future__ import annotations

from pathlib import Path
from unittest import TestCase

from spectra_alpha2 import policy, portfolio

ROOT = Path(__file__).resolve().parents[1]


class NeuralVisualIntegrationTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / "spectra_alpha2" / "desktop.html").read_text(encoding="utf-8")
        cls.app_source = (ROOT / "spectra_alpha2" / "desktop.py").read_text(encoding="utf-8")

    def test_vendored_webgl_runtime_and_static_route(self):
        asset = ROOT / "spectra_alpha2" / "assets" / "three.min.js"
        self.assertTrue(asset.exists())
        self.assertGreater(asset.stat().st_size, 100_000)
        self.assertIn('<script src="/assets/three.min.js"></script>', self.html)
        self.assertIn('elif self.path == "/assets/three.min.js"', self.app_source)

    def test_neural_core_mounted_in_existing_overview_panel(self):
        self.assertIn('System state visualization', self.html)
        self.assertIn('id="systemStage"', self.html)
        self.assertIn('id="intelStage"', self.html)
        self.assertIn("view==='overview'?$('systemStage')", self.html)
        self.assertIn("target.appendChild(canvas)", self.html)  # one shared context
        self.assertIn("System state visualization", self.html)

    def test_visual_state_adapter_is_read_only_and_event_backed(self):
        self.assertIn('const VisualAdapter=(()=>{', self.html)
        for evidence in ("core_offline", "connector_unavailable", "reconciliation_exception",
                         "uncertain_execution", "buy_submitted", "exit_submitted",
                         "dca_pending", "recovery_pending"):
            self.assertIn(evidence, self.html)
        self.assertIn("VisualAdapter.evaluate()", self.html)
        self.assertNotIn("governor.allocate", self.html[self.html.index('const VisualAdapter'):])

    def test_quality_levels_fallback_and_reduced_motion(self):
        for level in ("high:", "balanced:", "low:"):
            self.assertIn(level, self.html)
        self.assertIn("webglcontextlost", self.html)
        self.assertIn("svg-fallback", self.html)
        self.assertIn("prefers-reduced-motion: reduce", self.html)
        self.assertIn("id=\"reduceMotion\"", self.html)
        self.assertIn("id=\"visualQuality\"", self.html)

    def test_position_grouping_and_two_decimal_percentage_presentation(self):
        self.assertIn("function renderAssetGroups", self.html)
        self.assertIn("function renderLifecycle", self.html)
        self.assertIn("MEAN RECOVERY", self.html)
        self.assertIn("2-active-shard limit", self.html)
        self.assertIn("const pctDisplay=", self.html)
        self.assertIn("n.toFixed(2)+'%'", self.html)

    def test_portfolio_exposes_fragment_identity_without_changing_money(self):
        self.assertIn('"action_id": str(lot.get("action_id") or "INITIAL")',
                      (ROOT / "spectra_alpha2" / "portfolio.py").read_text(encoding="utf-8"))
        self.assertEqual(policy.INITIAL_ENTRY_BUDGET, policy.Decimal("6250"))
        self.assertEqual(policy.VCAP_RECOVERY_POOL, policy.Decimal("18750"))

    def test_no_avatar_or_character_artifacts(self):
        lowered = self.html.lower()
        start = lowered.index("system state visualization")
        segment = lowered[start:start + 2500]
        for banned in ("avatar", "robot", "humanoid", "character"):
            self.assertNotIn(banned, segment.lower())
