"""Portfolio valuation from confirmed fills, fees and exact-pair market prices."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

from spectra_alpha2 import desktop, portfolio

NOW = 1_800_000_000.0


def lot(**overrides):
    row = {
        "lot_id": "L1", "position_id": "P1", "reservation_id": "R1", "asset_id": "AAA-USD",
        "status": "ACTIVE", "gross_buy_notional": "100", "buy_fee_quote": "0.4",
        "filled_quantity": "1", "remaining_quantity": "1",
        "remaining_cost_basis_quote": "100.4", "reserved_exit_quantity": "0",
        "gross_sell_proceeds": "0", "sell_fee_quote": "0", "realized_pnl_quote": "0",
    }
    row.update(overrides)
    return row


def ticker(price, timestamp=NOW - 5):
    return {"AAA-USD": {"price": price, "timestamp": timestamp}}


def evaluate(price, **overrides):
    rows = portfolio.build_rows([lot(**overrides)], {}, {}, ticker(price), now=NOW)
    return rows[0], portfolio.summarize(rows)


class PortfolioCalculationTests(unittest.TestCase):
    def test_profitable_position_is_net_of_entry_fee(self):
        row, summary = evaluate(120)
        self.assertAlmostEqual(row["numeric"]["net"], 19.6)
        self.assertAlmostEqual(row["numeric"]["gross"], 20)
        self.assertEqual(row["pnl_percent"], "+19.5219%")
        self.assertEqual(row["state"], "open_filled")
        self.assertEqual(summary["profitable_count"], 1)

    def test_losing_position(self):
        row, summary = evaluate(80)
        self.assertAlmostEqual(row["numeric"]["net"], -20.4)
        self.assertEqual(summary["losing_count"], 1)
        self.assertEqual(summary["indicator"], "loss")

    def test_break_even_position(self):
        row, summary = evaluate(100.4)
        self.assertAlmostEqual(row["numeric"]["net"], 0)
        self.assertEqual(summary["breakeven_count"], 1)
        self.assertEqual(summary["indicator"], "neutral")

    def test_partial_fill_uses_remaining_quantity_and_actual_price(self):
        row, _ = evaluate(120, filled_quantity="2", remaining_quantity="1",
                          gross_buy_notional="200", buy_fee_quote="0.8",
                          remaining_cost_basis_quote="200.8")
        self.assertEqual(row["quantity"], "1.0000000000")
        self.assertIn("100.0000000000", row["average_entry"])
        self.assertAlmostEqual(row["numeric"]["net"], 120 - 200.8)

    def test_multiple_fills_at_different_prices_aggregate_correctly(self):
        row, _ = evaluate(110, filled_quantity="3", remaining_quantity="3",
                          gross_buy_notional="300", buy_fee_quote="1.2",
                          remaining_cost_basis_quote="301.2")
        self.assertIn("100.0000000000", row["average_entry"])
        self.assertAlmostEqual(row["numeric"]["basis"], 301.2)

    def test_missing_price_reports_unavailable_not_zero(self):
        rows = portfolio.build_rows([lot()], {}, {}, {}, now=NOW)
        row = rows[0]
        self.assertIsNone(row["numeric"]["net"])
        self.assertEqual(row["market_price"], "—")
        self.assertEqual(row["price_availability"], "unavailable")
        self.assertEqual(portfolio.summarize(rows)["unpriced_count"], 1)

    def test_stale_price_is_flagged_and_excluded_from_totals(self):
        rows = portfolio.build_rows([lot()], {}, {}, ticker(120, NOW - 500), now=NOW)
        row = rows[0]
        self.assertEqual(row["state"], "stale_price")
        self.assertEqual(portfolio.summarize(rows)["stale_count"], 1)
        self.assertEqual(portfolio.summarize(rows)["market_value"], "0.00000000")

    def test_unrelated_pair_price_is_never_used(self):
        price, stamp, availability = portfolio.price_for({"BBB-USD": {"price": 999, "timestamp": NOW}}, "AAA-USD", NOW)
        self.assertIsNone(price)
        self.assertEqual(availability, "unavailable")

    def test_pending_order_without_fill_is_not_a_holding(self):
        rows = portfolio.build_rows([lot(filled_quantity="0", remaining_quantity="0",
                                         gross_buy_notional="0", buy_fee_quote="0",
                                         remaining_cost_basis_quote="0", status="RESERVED")],
                                    {"P1": {"status": "RESERVED"}}, {}, {}, now=NOW)
        row = rows[0]
        self.assertEqual(row["state"], "reserved")
        self.assertEqual(portfolio.summarize(rows)["holding_count"], 0)
        self.assertEqual(portfolio.summarize(rows)["pending_count"], 1)

    def test_partial_external_fill_is_uncertain(self):
        reservation = {"status": "SUBMITTED", "uncertain": True}
        rows = portfolio.build_rows([lot(filled_quantity="0", remaining_quantity="0",
                                         remaining_cost_basis_quote="0", status="RESERVED")],
                                    {"P1": {"status": "RESERVED"}}, {"R1": reservation}, {}, now=NOW)
        self.assertEqual(rows[0]["state"], "uncertain")

    def test_pending_exit_is_distinct(self):
        rows = portfolio.build_rows([lot(reserved_exit_quantity="1")], {}, {}, ticker(120), now=NOW)
        self.assertEqual(rows[0]["state"], "pending_exit")

    def test_reconciliation_exception_is_explicit(self):
        rows = portfolio.build_rows([lot()], {}, {"R1": {"reconciliation_exception": True}},
                                    ticker(120), now=NOW)
        self.assertEqual(rows[0]["state"], "reconciliation_exception")
        self.assertEqual(portfolio.summarize(rows)["exception_count"], 1)

    def test_totals_match_independent_calculation(self):
        lots = [
            lot(lot_id="L1", asset_id="AAA-USD", gross_buy_notional="100", buy_fee_quote="0.4",
                remaining_cost_basis_quote="100.4", remaining_quantity="1", filled_quantity="1"),
            lot(lot_id="L2", asset_id="BBB-USD", gross_buy_notional="50", buy_fee_quote="0.2",
                remaining_cost_basis_quote="50.2", remaining_quantity="2", filled_quantity="2"),
        ]
        prices = {"AAA-USD": {"price": 120, "timestamp": NOW},
                  "BBB-USD": {"price": 30, "timestamp": NOW}}
        rows = portfolio.build_rows(lots, {}, {}, prices, now=NOW)
        summary = portfolio.summarize(rows)
        self.assertAlmostEqual(float(summary["invested_cost_basis"]), 150.6)
        self.assertAlmostEqual(float(summary["market_value"]), 180)
        self.assertAlmostEqual(float(summary["unrealized_net"]), 29.4)
        self.assertAlmostEqual(float(summary["total_fees"]), 0.6)
        self.assertEqual(summary["profitable_count"], 2)


class PortfolioEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.environ.get("TMPDIR", "/tmp")) / "spectra-portfolio-tests"
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.db = self.tmp / "ledger.sqlite3"
        self.db.unlink(missing_ok=True)
        connection = sqlite3.connect(self.db)
        connection.executescript("""
            CREATE TABLE position_lots (lot_id TEXT, position_id TEXT, asset_id TEXT, reservation_id TEXT, status TEXT,
              gross_buy_notional TEXT, buy_fee_quote TEXT, filled_quantity TEXT, remaining_quantity TEXT,
              remaining_cost_basis_quote TEXT, reserved_exit_quantity TEXT, gross_sell_proceeds TEXT,
              sell_fee_quote TEXT, realized_pnl_quote TEXT, created_at REAL, updated_at REAL);
            CREATE TABLE positions (position_id TEXT, asset_id TEXT, strategy_origin TEXT,
              reference_price TEXT, status TEXT, gross_committed TEXT, manual_review_required INTEGER,
              manual_review_reason TEXT, manual_review_at REAL, created_at REAL, updated_at REAL);
            CREATE TABLE reservations (reservation_id TEXT, idempotency_key TEXT, position_id TEXT,
              asset_id TEXT, strategy_origin TEXT, action_id TEXT, pool_id TEXT, gross_notional TEXT,
              fee_reserve TEXT, status TEXT, expires_at REAL, order_id TEXT, actual_gross TEXT,
              actual_fee TEXT, created_at REAL, updated_at REAL);
            CREATE TABLE events (event_id INTEGER, event_type TEXT, entity_id TEXT, payload TEXT,
              occurred_at REAL);
        """)
        connection.execute("INSERT INTO position_lots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           ("L1", "P1", "AAA-USD", "R0", "ACTIVE", "100", "0.4", "1", "1", "100.4",
                            "0", "0", "0", "0", 0, 0))
        connection.execute("INSERT INTO positions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           ("P1", "AAA-USD", "TOP_GAINER", "100", "OPEN", "100", 0, None, None, 0, 0))
        connection.commit()
        connection.close()
        desktop.LEDGER_CACHE["at"] = 0.0
        desktop.MARKET_CACHE["at"] = 0.0
        self._patches = [
            patch.object(desktop, "_core_db_path", return_value=self.db),
            patch.object(desktop, "_market_tickers", return_value={
                "AAA-USD": {"price": 120, "timestamp": NOW}}),
            patch.object(desktop, "_connector_orders", return_value=[]),
        ]
        for item in self._patches:
            item.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), desktop.DesktopHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        for item in reversed(self._patches):
            item.stop()

    def test_endpoint_uses_real_sqlite_and_exact_pair_price(self):
        with urlopen(self.base + "/api/portfolio", timeout=5) as response:
            payload = json.loads(response.read())
        self.assertEqual(response.status, 200)
        self.assertEqual(payload["rows"][0]["asset"], "AAA-USD")
        self.assertAlmostEqual(float(payload["summary"]["unrealized_net"]), 19.6)
        self.assertIsNone(payload["account_equity"])
        self.assertEqual(payload["errors"], [])

    def test_endpoint_marks_reconciliation_exception_from_ledger_and_connector(self):
        connection = sqlite3.connect(self.db)
        connection.execute("INSERT INTO reservations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           ("R1", "k", "P2", "PAXG-USD", "TOP_GAINER", "INITIAL", "INITIAL",
                            "30", "0.12", "RELEASED", 0, "buy://PAXG-USD/x", "0", "0", 0, 0))
        connection.commit()
        connection.close()
        connection = sqlite3.connect(self.db)
        connection.execute("""INSERT INTO position_lots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                           ("L2", "P2", "PAXG-USD", "R1", "AVAILABLE", "0", "0", "0", "0", "0",
                            "0", "0", "0", "0", 0, 0))
        connection.commit()
        connection.close()
        desktop.LEDGER_CACHE["at"] = 0.0
        with patch.object(desktop, "_connector_orders", return_value=[
            {"order_id": "buy://PAXG-USD/x", "status": "FILLED"}]):
            with urlopen(self.base + "/api/portfolio", timeout=5) as response:
                payload = json.loads(response.read())
        states = {row["asset"]: row["state"] for row in payload["rows"]}
        self.assertEqual(states["PAXG-USD"], "reconciliation_exception")
        self.assertEqual(payload["summary"]["exception_count"], 1)


if __name__ == "__main__":
    unittest.main()
