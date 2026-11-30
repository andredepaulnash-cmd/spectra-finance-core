"""Runtime health and unavailable-price presentation regressions."""
from __future__ import annotations

import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from spectra_alpha2 import desktop, portfolio

ROOT = Path(__file__).resolve().parents[1]


class UnavailablePricePresentationTests(TestCase):
    def test_summary_reports_priced_count_without_changing_money(self):
        rows = portfolio.build_rows([], {}, {}, {}, now=1_800_000_000)
        summary = portfolio.summarize(rows)
        self.assertEqual(summary["priced_count"], 0)
        self.assertEqual(summary["market_value"], "0.00000000")
        self.assertEqual(summary["unrealized_percent"], "—")
        self.assertEqual(summary["holding_count"], 0)

    def test_priced_position_counts_as_priced(self):
        lot = {
            "lot_id": "L1", "position_id": "P1", "asset_id": "AAA-USD",
            "filled_quantity": "1", "remaining_quantity": "1",
            "gross_buy_notional": "100", "buy_fee_quote": "0.4",
            "remaining_cost_basis_quote": "100.4", "reserved_exit_quantity": "0",
            "gross_sell_proceeds": "0", "sell_fee_quote": "0", "realized_pnl_quote": "0",
        }
        rows = portfolio.build_rows([lot], {}, {},
                                    {"AAA-USD": {"price": "120", "timestamp": 1_800_000_000}},
                                    now=1_800_000_000)
        summary = portfolio.summarize(rows)
        self.assertEqual(summary["priced_count"], 1)
        self.assertAlmostEqual(float(summary["market_value"]), 120.0)

    def test_dashboard_never_shows_zero_as_unavailable_price(self):
        html = (ROOT / "spectra_alpha2" / "desktop.html").read_text(encoding="utf-8")
        self.assertIn("const priced=Number(s.priced_count||0);", html)
        self.assertIn("setText('pfValue',priced?(s.market_value||'—'):'—')", html)
        self.assertIn("setText('pfPct',priced?pctDisplay(s.unrealized_percent):'—')", html)
        self.assertIn("noPrices?'MARKET DATA UNAVAILABLE'", html)
        self.assertIn("d.market_feed.ticker_count===0", html)


class PaperHealthReportingTests(TestCase):
    def test_core_status_timeout_covers_observed_status_latency(self):
        # Measured healthy Core status snapshot: ~12.4s under active cycles.
        self.assertGreaterEqual(desktop.CORE_STATUS_TIMEOUT_SECONDS, 20)

    def test_status_payload_propagates_api_and_core_failures(self):
        with patch.object(desktop, "_api_health", return_value={"online": False, "paper_flags_valid": False,
                                                                "detail": "Connection refused"}), \
             patch.object(desktop, "_core_status", side_effect=RuntimeError("container not running")), \
             patch.object(desktop, "_last_cycle", return_value={}), \
             patch.object(desktop, "_policy_from_env", return_value={}):
            payload = desktop.status_payload()
        self.assertFalse(payload["api"]["online"])
        self.assertFalse(payload["core_online"])
        self.assertIn("container not running", payload["core_error"])
        self.assertTrue(payload["paper_only"] is False or payload["api"]["paper_flags_valid"] is False)

    def test_market_ticker_failure_is_visible_not_silent(self):
        with patch.object(desktop, "_api_get", side_effect=OSError("Connection refused")):
            with self.assertRaises(OSError):
                desktop._market_tickers()


class PendingLifecycleTests(TestCase):
    def test_portfolio_distinguishes_reserved_from_holding(self):
        rows = portfolio.build_rows([{
            "lot_id": "R1", "position_id": "P1", "asset_id": "AAA-USD",
            "filled_quantity": "0", "remaining_quantity": "0", "gross_buy_notional": "0",
            "buy_fee_quote": "0", "remaining_cost_basis_quote": "0", "reserved_exit_quantity": "0",
            "gross_sell_proceeds": "0", "sell_fee_quote": "0", "realized_pnl_quote": "0",
            "status": "RESERVED",
        }], {"P1": {"status": "RESERVED"}}, {}, {}, now=1_800_000_000)
        summary = portfolio.summarize(rows)
        self.assertEqual(summary["holding_count"], 0)
        self.assertEqual(summary["pending_count"], 1)
        self.assertEqual(rows[0]["state"], "reserved")
        self.assertEqual(rows[0]["numeric"]["net"], None)

    def test_pending_exit_does_not_create_realized_pnl(self):
        rows = portfolio.build_rows([{
            "lot_id": "L1", "position_id": "P1", "asset_id": "AAA-USD",
            "filled_quantity": "1", "remaining_quantity": "1", "gross_buy_notional": "100",
            "buy_fee_quote": "0.4", "remaining_cost_basis_quote": "100.4",
            "reserved_exit_quantity": "1", "gross_sell_proceeds": "0",
            "sell_fee_quote": "0", "realized_pnl_quote": "0",
        }], {"P1": {"status": "OPEN"}}, {}, {}, now=1_800_000_000)
        self.assertEqual(rows[0]["state"], "pending_exit")
        self.assertEqual(portfolio.summarize(rows)["realized"], "0.00000000")
