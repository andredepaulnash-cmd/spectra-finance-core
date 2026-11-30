"""Strategy conformance and presentation-unit regressions."""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest import TestCase

from spectra_alpha2 import policy, portfolio

ROOT = Path(__file__).resolve().parents[1]


def lot(**overrides):
    row = {
        "lot_id": "L1", "position_id": "P1", "asset_id": "AAA-USD",
        "filled_quantity": "1", "remaining_quantity": "1",
        "gross_buy_notional": "28.70", "buy_fee_quote": "0.1148",
        "remaining_cost_basis_quote": "28.8148", "reserved_exit_quantity": "0",
        "gross_sell_proceeds": "0", "sell_fee_quote": "0", "realized_pnl_quote": "-5.94",
    }
    row.update(overrides)
    return row


class PercentageUnitTests(TestCase):
    def test_backend_percent_string_is_scaled_once(self):
        rows = portfolio.build_rows([lot()], {}, {}, {}, now=1_800_000_000)
        self.assertEqual(rows[0]["pnl_percent"], "—")  # no price -> unavailable
        priced = portfolio.build_rows([lot()], {}, {},
                                      {"AAA-USD": {"price": "22", "timestamp": 1_800_000_000}},
                                      now=1_800_000_000)
        ratio = priced[0]["numeric"]["pnl_percent"]
        self.assertIsNotNone(ratio)
        self.assertAlmostEqual(float(ratio) * 100,
                               float(priced[0]["pnl_percent"].strip('%').replace('+', '')), places=4)

    def test_frontend_uses_backend_percent_string_not_fraction(self):
        html = (ROOT / "spectra_alpha2" / "desktop.html").read_text(encoding="utf-8")
        self.assertNotIn("pctDisplay(r.numeric&&r.numeric.pnl_percent)", html)
        self.assertIn("pctDisplay(r.pnl_percent)", html)

    def test_pending_count_definition(self):
        lots = [lot(lot_id="held"),
                lot(lot_id="reserved", filled_quantity="0", remaining_quantity="0",
                    gross_buy_notional="0", buy_fee_quote="0", remaining_cost_basis_quote="0",
                    status="RESERVED"),
                lot(lot_id="exit", reserved_exit_quantity="1")]
        rows = portfolio.build_rows(
            lots, {"P1": {"status": "OPEN"}}, {}, {}, now=1_800_000_000)
        summary = portfolio.summarize(rows)
        self.assertEqual(summary["holding_count"], 2)
        self.assertEqual(summary["pending_count"], 2)  # 1 reserved + 1 pending_exit
        self.assertEqual(summary["states"] if "states" in summary else summary["pending_count"], 2)


class StrategyRuleTests(TestCase):
    def test_take_profit_is_net_after_both_fees(self):
        basis = Decimal("100.4")
        gross = policy.gross_sell_notional_for_net_target(basis)
        net = gross - gross * policy.SELL_FEE_RATE
        self.assertGreaterEqual((net - basis) / basis, policy.NET_TAKE_PROFIT_RATE)

    def test_approved_ladder_unchanged(self):
        from spectra_alpha2.recovery import default_steps
        steps = default_steps()
        self.assertEqual([str(s.gross_notional) for s in steps],
                         ["30", "60", "120", "240", "120", "180", "240", "300", "360"])
        self.assertEqual([str(s.threshold) for s in steps[:4]],
                         ["-0.0177", "-0.0277", "-0.0477", "-0.0677"])

    def test_pools_unchanged(self):
        self.assertEqual(policy.PORTFOLIO_EQUITY, Decimal("25000"))
        self.assertEqual(policy.INITIAL_ENTRY_BUDGET, Decimal("6250"))
        self.assertEqual(policy.VCAP_RECOVERY_POOL, Decimal("18750"))
        self.assertEqual(policy.MAX_OPEN_POSITIONS, 74)
        self.assertEqual(policy.MAX_ASSET_GROSS_NOTIONAL, Decimal("1686.72"))
