"""Portfolio data-integrity boundary: exact Decimals, no display-string reparse."""
from __future__ import annotations

import json
import sqlite3
import threading
import unittest
from decimal import Decimal
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

from spectra_alpha2 import desktop, portfolio

NOW = 1_800_000_000.0


def lot(**overrides):
    row = {
        "lot_id": "L1", "position_id": "P1", "reservation_id": "R1", "asset_id": "AAA-USD",
        "filled_quantity": "1", "remaining_quantity": "1", "gross_buy_notional": "100",
        "buy_fee_quote": "0.4", "remaining_cost_basis_quote": "100.4",
        "reserved_exit_quantity": "0", "gross_sell_proceeds": "0",
        "sell_fee_quote": "0", "realized_pnl_quote": "0",
    }
    row.update(overrides)
    return row


def snapshot(lots, *, pools=None, positions=None, reservations=None, steps=None, shards=None):
    default_positions = {
        str(item["position_id"]): {
            "position_id": str(item["position_id"]), "asset_id": item["asset_id"],
            "status": "OPEN", "reference_price": "100", "strategy_origin": "TOP_GAINER",
            "manual_review_required": 0, "manual_review_reason": None,
        } for item in lots
    }
    return {
        "lots": lots, "positions": positions or default_positions,
        "reservations": reservations or {},
        "events": [], "steps": steps or [], "shards": shards or [],
        "pools": pools if pools is not None else [{"pool_id": "INITIAL", "recovered": "0"}],
    }


def payload(lots, tickers=None, *, ledger=None, pools=None):
    led = ledger or snapshot(lots, pools=pools)
    tks = tickers if tickers is not None else {"AAA-USD": {"price": "150", "timestamp": NOW}}
    with patch.object(desktop, "_ledger_snapshot", return_value=led), \
         patch.object(desktop, "_market_tickers", return_value=tks), \
         patch.object(desktop, "_connector_orders", return_value=[]):
        return desktop.portfolio_payload()


class PortfolioIntegrityTests(unittest.TestCase):
    def test_large_formatted_totals_no_longer_raise_conversion_syntax(self):
        # Exact reproduction of the 503: formatted values >= $1,000 used to be
        # re-parsed with Decimal(summary["market_value"]) -> ConversionSyntax.
        result = payload([lot(filled_quantity="10", remaining_quantity="10",
                              gross_buy_notional="1000", buy_fee_quote="4",
                              remaining_cost_basis_quote="1004")])
        self.assertEqual(result["summary"]["invested_cost_basis"], "1,004.00000000")
        self.assertEqual(result["summary"]["market_value"], "1,500.00000000")
        self.assertEqual(Decimal(result["strategy"]["concentration"]),
                         Decimal("1004") / Decimal("1500"))
        self.assertEqual(result["errors"], [])

    def test_valid_decimal_strings_and_numeric_representations(self):
        values = [
            lot(gross_buy_notional=Decimal("100.5"), buy_fee_quote=0.4,
                remaining_cost_basis_quote="100.9"),
            lot(gross_buy_notional=100, buy_fee_quote="0.40",
                remaining_cost_basis_quote=Decimal("100.40")),
        ]
        result = payload(values)
        self.assertEqual(result["summary"]["invested_cost_basis"], "201.30000000")
        self.assertEqual(result["summary"]["total_fees"], "0.80000000")

    def test_missing_optional_values_are_legitimate_zero_not_fabrication(self):
        row = lot(sell_fee_quote=None, gross_sell_proceeds="", realized_pnl_quote=None)
        result = payload([row])
        self.assertEqual(result["summary"]["realized"], "0.00000000")
        self.assertEqual(result["summary"]["total_fees"], "0.40000000")
        self.assertEqual(result["rows"][0]["realized_pnl"], "0.00000000")

    def test_malformed_persisted_value_is_traceable_data_integrity_error(self):
        with self.assertRaises(portfolio.PortfolioDataError) as ctx:
            payload([lot(filled_quantity="not-a-number")])
        self.assertIn("filled_quantity", str(ctx.exception))
        self.assertIn("L1", str(ctx.exception))
        with self.assertRaises(portfolio.PortfolioDataError):
            payload([lot(buy_fee_quote="1,000.00")])
        with self.assertRaises(portfolio.PortfolioDataError):
            payload([lot(remaining_cost_basis_quote="NaN")])

    def test_decimal_precision_is_preserved_at_boundary(self):
        row = lot(gross_buy_notional="0.12345678", buy_fee_quote="0.00000001",
                  remaining_cost_basis_quote="0.12345679", filled_quantity="1",
                  remaining_quantity="1")
        result = payload([row], {"AAA-USD": {"price": "0.12345679", "timestamp": NOW}})
        self.assertEqual(result["rows"][0]["cost_basis"], "0.12345679")
        self.assertEqual(result["summary"]["invested_cost_basis"], "0.12345679")
        self.assertEqual(result["summary"]["unrealized_net"], "0.00000000")
        self.assertEqual(Decimal(result["strategy"]["concentration"]), Decimal("1"))

    def test_empty_portfolio_is_empty_not_fabricated(self):
        result = payload([], tickers={})
        self.assertEqual(result["rows"], [])
        self.assertEqual(result["summary"]["holding_count"], 0)
        self.assertEqual(result["summary"]["invested_cost_basis"], "0.00000000")
        self.assertEqual(result["summary"]["unrealized_percent"], "—")
        self.assertEqual(result["strategy"]["concentration"], "0")
        self.assertEqual(result["errors"], [])

    def test_unpriced_portfolio_reports_unavailable_percent_not_zero(self):
        result = payload([lot()], tickers={})
        self.assertEqual(result["summary"]["unpriced_count"], 1)
        self.assertEqual(result["summary"]["unrealized_percent"], "—")
        self.assertEqual(result["summary"]["invested_cost_basis"], "100.40000000")

    def test_confirmed_fills_and_large_realized_pnl_are_preserved(self):
        lots = [
            lot(lot_id="L1", realized_pnl_quote="1234.5678", sell_fee_quote="1.25",
                gross_sell_proceeds="1500", remaining_quantity="0", filled_quantity="10",
                gross_buy_notional="1000", buy_fee_quote="4",
                remaining_cost_basis_quote="1004"),
            lot(lot_id="L2"),
        ]
        result = payload(lots)
        self.assertEqual(result["summary"]["realized"], "1,234.56780000")
        self.assertEqual(result["summary"]["total_fees"], "5.65000000")
        self.assertEqual(result["rows"][0]["state"], "closed")
        self.assertEqual(result["rows"][1]["state"], "open_filled")

    def test_recovery_steps_stored_as_action_type_are_serialized(self):
        ledger = snapshot([lot()], steps=[{
            "position_id": "P1", "step_id": "DCA_1", "action_type": "DCA",
            "status": "FILLED", "reservation_id": "R1", "drawdown": "-0.0177", "updated_at": 0,
        }])
        with patch.object(desktop, "_ledger_snapshot", return_value=ledger), \
             patch.object(desktop, "_market_tickers", return_value={"AAA-USD": {"price": 120, "timestamp": NOW}}), \
             patch.object(desktop, "_connector_orders", return_value=[]):
            result = desktop.portfolio_payload()
        self.assertEqual(result["rows"][0]["dca_steps_completed"], ["DCA_1"])
        self.assertEqual(result["rows"][0]["vcap_stage"], "DCA")
        self.assertEqual(result["rows"][0]["governor_reason"], "authorized")

    def test_persistence_across_restart_like_reload(self):
        lots = [lot(filled_quantity="10", remaining_quantity="10",
                    gross_buy_notional="1000", buy_fee_quote="4",
                    remaining_cost_basis_quote="1004")]
        led = snapshot(lots)
        first = payload([], ledger=led)
        desktop.LEDGER_CACHE["at"] = 0.0
        desktop.LEDGER_CACHE["value"] = None
        second = payload([], ledger=led)
        self.assertEqual(first["summary"], second["summary"])
        self.assertEqual(first["strategy"], second["strategy"])


class PortfolioEndpointIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path("/tmp") / "spectra-portfolio-integrity-tests"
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
        self.insert_lot("L1", "1000", "4", "10", "10", "1004")
        connection.close()
        desktop.LEDGER_CACHE["at"] = 0.0
        desktop.LEDGER_CACHE["value"] = None
        desktop.MARKET_CACHE["at"] = 0.0
        self.patches = [
            patch.object(desktop, "_core_db_path", return_value=self.db),
            patch.object(desktop, "_market_tickers", return_value={
                "AAA-USD": {"price": "150", "timestamp": NOW}}),
            patch.object(desktop, "_connector_orders", return_value=[]),
        ]
        for item in self.patches:
            item.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), desktop.DesktopHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        for item in reversed(self.patches):
            item.stop()

    def insert_lot(self, lot_id, gross, fee, filled, remaining, basis):
        connection = sqlite3.connect(self.db)
        connection.execute("INSERT INTO position_lots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (lot_id, "P1", "AAA-USD", "R0", "ACTIVE", gross, fee, filled,
                            remaining, basis, "0", "0", "0", "0", 0, 0))
        connection.execute("INSERT OR REPLACE INTO positions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           ("P1", "AAA-USD", "TOP_GAINER", "100", "OPEN", "100", 0, None, None, 0, 0))
        connection.commit()
        connection.close()

    def get(self):
        with urlopen(self.base + "/api/portfolio", timeout=5) as response:
            return response.status, json.loads(response.read())

    def test_endpoint_populated_large_values_serializes_without_conversion_error(self):
        status, body = self.get()
        self.assertEqual(status, 200)
        self.assertEqual(body["summary"]["market_value"], "1,500.00000000")
        self.assertEqual(Decimal(body["strategy"]["concentration"]), Decimal("1004") / Decimal("1500"))
        self.assertEqual(body["errors"], [])

    def test_endpoint_reports_data_integrity_for_malformed_record(self):
        connection = sqlite3.connect(self.db)
        connection.execute("UPDATE position_lots SET filled_quantity='broken' WHERE lot_id='L1'")
        connection.commit()
        connection.close()
        desktop.LEDGER_CACHE["at"] = 0.0
        with self.assertRaises(HTTPError) as ctx:
            self.get()
        body = json.loads(ctx.exception.read())
        self.assertEqual(ctx.exception.code, 503)
        self.assertTrue(body["data_integrity"])
        self.assertIn("PORTFOLIO_DATA_INTEGRITY", body["error"])
        self.assertIn("filled_quantity", body["error"])
        self.assertEqual(body["rows"], [])
        self.assertEqual(body["summary"], {})

    def test_endpoint_empty_portfolio(self):
        connection = sqlite3.connect(self.db)
        connection.execute("DELETE FROM position_lots")
        connection.execute("DELETE FROM positions")
        connection.commit()
        connection.close()
        desktop.LEDGER_CACHE["at"] = 0.0
        status, body = self.get()
        self.assertEqual(status, 200)
        self.assertEqual(body["rows"], [])
        self.assertEqual(body["summary"]["holding_count"], 0)


if __name__ == "__main__":
    unittest.main()
